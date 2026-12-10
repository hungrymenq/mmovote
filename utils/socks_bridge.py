"""Локальный HTTP-прокси шлюз поверх удалённого SOCKS5 (socks5h — DNS на стороне прокси)."""
import asyncio
import ipaddress
import logging
import socket
import struct
import threading
from typing import Optional
from urllib.parse import urlsplit

logger = logging.getLogger("mmovote.socks_bridge")


class Socks5HttpBridge:
    """Поднимает локальный 127.0.0.1 HTTP CONNECT/HTTP прокси поверх удалённого SOCKS5."""

    def __init__(
        self,
        socks_host: str,
        socks_port: int,
        username: str = "",
        password: str = "",
        connect_timeout: float = 12.0,
    ):
        self.socks_host = socks_host
        self.socks_port = int(socks_port)
        self.username = username or ""
        self.password = password or ""
        self.connect_timeout = float(connect_timeout)

        self.local_host = "127.0.0.1"
        self.local_port: int = 0
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._server: Optional[asyncio.AbstractServer] = None
        self._thread: Optional[threading.Thread] = None
        self._ready = threading.Event()
        self._start_error: Optional[BaseException] = None
        self._stopping = False
        self._active_writers: set[asyncio.StreamWriter] = set()

    @property
    def local_url(self) -> str:
        return f"http://{self.local_host}:{self.local_port}"

    def start(self, timeout: float = 5.0) -> "Socks5HttpBridge":
        if self._thread and self._thread.is_alive():
            return self
        self._stopping = False
        self._ready.clear()
        self._start_error = None
        self._thread = threading.Thread(
            target=self._run_loop,
            name=f"socks5-bridge-{self.socks_host}:{self.socks_port}",
            daemon=True,
        )
        self._thread.start()
        if not self._ready.wait(timeout=timeout):
            self.stop()
            raise RuntimeError("Таймаут запуска локального SOCKS5-моста")
        if self._start_error is not None:
            err = self._start_error
            self.stop()
            raise RuntimeError(f"Не удалось запустить локальный SOCKS5-мост: {err}") from err
        return self

    def stop(self) -> None:
        self._stopping = True
        loop = self._loop
        if loop and loop.is_running():
            try:
                fut = asyncio.run_coroutine_threadsafe(self._shutdown(), loop)
                fut.result(timeout=3.0)
            except Exception:
                try:
                    loop.call_soon_threadsafe(loop.stop)
                except Exception:
                    pass
        if self._thread and self._thread.is_alive() and threading.current_thread() is not self._thread:
            self._thread.join(timeout=2.0)
        self._thread = None
        self._loop = None
        self._server = None

    def _run_loop(self) -> None:
        loop = asyncio.new_event_loop()
        self._loop = loop
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(self._start_server())
        except BaseException as exc:
            self._start_error = exc
            self._ready.set()
            try:
                loop.close()
            except Exception:
                pass
            return

        self._ready.set()
        try:
            loop.run_forever()
        finally:
            try:
                pending = asyncio.all_tasks(loop)
                for task in pending:
                    task.cancel()
                if pending:
                    loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
                loop.run_until_complete(loop.shutdown_asyncgens())
            except Exception:
                pass
            try:
                loop.close()
            except Exception:
                pass

    async def _start_server(self) -> None:
        self._server = await asyncio.start_server(
            self._handle_client,
            self.local_host,
            0,
            reuse_address=True,
        )
        sock = self._server.sockets[0]
        self.local_port = sock.getsockname()[1]

    async def _shutdown(self) -> None:
        if self._server is not None:
            self._server.close()
            try:
                await asyncio.wait_for(self._server.wait_closed(), timeout=1.5)
            except Exception:
                pass
        for writer in list(self._active_writers):
            try:
                writer.close()
            except Exception:
                pass
        self._active_writers.clear()
        if self._loop and self._loop.is_running():
            self._loop.stop()

    async def _open_socks5_tunnel(self, dest_host: str, dest_port: int):
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(self.socks_host, self.socks_port),
            timeout=self.connect_timeout,
        )
        self._active_writers.add(writer)
        try:
            # 1. Выбор метода авторизации RFC 1928
            if self.username or self.password:
                writer.write(b"\x05\x02\x00\x02")
            else:
                writer.write(b"\x05\x00")
            await asyncio.wait_for(writer.drain(), timeout=self.connect_timeout)

            greeting = await asyncio.wait_for(reader.readexactly(2), timeout=self.connect_timeout)
            if greeting[0] != 0x05:
                raise OSError(f"Некорректный ответ SOCKS5: {greeting!r}")
            method = greeting[1]
            if method == 0xFF:
                raise PermissionError("SOCKS5 отклонил предложенные методы авторизации")
            if method == 0x02:
                u_bytes = self.username.encode("utf-8")
                p_bytes = self.password.encode("utf-8")
                if len(u_bytes) > 255 or len(p_bytes) > 255:
                    raise ValueError("SOCKS5 auth слишком длинный")
                auth_pkt = struct.pack("!BB", 0x01, len(u_bytes)) + u_bytes + struct.pack("!B", len(p_bytes)) + p_bytes
                writer.write(auth_pkt)
                await asyncio.wait_for(writer.drain(), timeout=self.connect_timeout)
                auth_resp = await asyncio.wait_for(reader.readexactly(2), timeout=self.connect_timeout)
                if auth_resp[1] != 0x00:
                    raise PermissionError("Неверный логин или пароль SOCKS5")
            elif method != 0x00:
                raise OSError(f"Неподдерживаемый метод авторизации SOCKS5: {method}")

            # 2. Команда CONNECT (socks5h — доменное имя передаём напрямую прокси)
            try:
                ip_obj = ipaddress.ip_address(dest_host)
                if ip_obj.version == 4:
                    addr_part = b"\x01" + ip_obj.packed
                else:
                    addr_part = b"\x04" + ip_obj.packed
            except ValueError:
                host_bytes = dest_host.encode("idna")
                if len(host_bytes) > 255:
                    raise ValueError(f"Слишком длинный хост для SOCKS5: {dest_host}")
                addr_part = b"\x03" + struct.pack("!B", len(host_bytes)) + host_bytes

            req_pkt = b"\x05\x01\x00" + addr_part + struct.pack("!H", int(dest_port))
            writer.write(req_pkt)
            await asyncio.wait_for(writer.drain(), timeout=self.connect_timeout)

            rep_head = await asyncio.wait_for(reader.readexactly(4), timeout=self.connect_timeout)
            if rep_head[0] != 0x05 or rep_head[1] != 0x00:
                raise OSError(f"SOCKS5 CONNECT отклонён, код={rep_head[1]}")
            atyp = rep_head[3]
            if atyp == 0x01:
                await asyncio.wait_for(reader.readexactly(6), timeout=self.connect_timeout)
            elif atyp == 0x03:
                alen = (await asyncio.wait_for(reader.readexactly(1), timeout=self.connect_timeout))[0]
                await asyncio.wait_for(reader.readexactly(alen + 2), timeout=self.connect_timeout)
            elif atyp == 0x04:
                await asyncio.wait_for(reader.readexactly(18), timeout=self.connect_timeout)
            else:
                raise OSError(f"Неподдерживаемый ATYP SOCKS5: {atyp}")

            return reader, writer
        except Exception:
            self._close_writer(writer)
            raise

    def _close_writer(self, writer: Optional[asyncio.StreamWriter]) -> None:
        if writer is None:
            return
        self._active_writers.discard(writer)
        try:
            writer.close()
        except Exception:
            pass

    @staticmethod
    async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while True:
                data = await reader.read(65536)
                if not data:
                    break
                writer.write(data)
                await writer.drain()
        except Exception:
            pass
        finally:
            try:
                if writer.can_write_eof():
                    writer.write_eof()
            except Exception:
                pass

    async def _handle_client(self, client_reader: asyncio.StreamReader, client_writer: asyncio.StreamWriter) -> None:
        self._active_writers.add(client_writer)
        upstream_writer: Optional[asyncio.StreamWriter] = None
        try:
            buf = b""
            while b"\r\n\r\n" not in buf:
                chunk = await asyncio.wait_for(client_reader.read(8192), timeout=15.0)
                if not chunk:
                    return
                buf += chunk
                if len(buf) > 65536:
                    client_writer.write(b"HTTP/1.1 431 Request Header Fields Too Large\r\n\r\n")
                    await client_writer.drain()
                    return

            head_bytes, rest = buf.split(b"\r\n\r\n", 1)
            lines = head_bytes.split(b"\r\n")
            if not lines:
                return
            req_line = lines[0].decode("latin1")
            parts = req_line.split(" ", 2)
            if len(parts) != 3:
                return
            method, target, version = parts
            method_u = method.upper()

            if method_u == "CONNECT":
                host, _, port_s = target.rpartition(":")
                if host.startswith("[") and host.endswith("]"):
                    host = host[1:-1]
                dest_host = host or target
                dest_port = int(port_s) if port_s.isdigit() else 443
                upstream_reader, upstream_writer = await self._open_socks5_tunnel(dest_host, dest_port)
                client_writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                await client_writer.drain()
                if rest:
                    upstream_writer.write(rest)
                    await upstream_writer.drain()
            else:
                parsed = urlsplit(target)
                dest_host = parsed.hostname or ""
                if not dest_host:
                    for hline in lines[1:]:
                        if hline.lower().startswith(b"host:"):
                            hval = hline.split(b":", 1)[1].decode("latin1").strip()
                            if ":" in hval and not hval.startswith("["):
                                dest_host, p_s = hval.rsplit(":", 1)
                                dest_port = int(p_s) if p_s.isdigit() else 80
                            else:
                                dest_host = hval.strip("[]")
                                dest_port = 80
                            break
                    else:
                        return
                else:
                    dest_port = parsed.port or (443 if parsed.scheme == "https" else 80)

                rel_path = parsed.path or "/"
                if parsed.query:
                    rel_path = f"{rel_path}?{parsed.query}"

                upstream_reader, upstream_writer = await self._open_socks5_tunnel(dest_host, dest_port)

                out_headers = [f"{method} {rel_path} {version}".encode("latin1")]
                for hline in lines[1:]:
                    low = hline.lower()
                    if low.startswith((b"proxy-connection:", b"proxy-authorization:")):
                        continue
                    out_headers.append(hline)
                upstream_payload = b"\r\n".join(out_headers) + b"\r\n\r\n" + rest
                upstream_writer.write(upstream_payload)
                await upstream_writer.drain()

            t1 = asyncio.create_task(self._pipe(client_reader, upstream_writer))
            t2 = asyncio.create_task(self._pipe(upstream_reader, client_writer))
            await asyncio.gather(t1, t2, return_exceptions=True)
        except Exception as exc:
            logger.debug("Ошибка туннеля SOCKS5->HTTP (%s:%s): %s", self.socks_host, self.socks_port, exc)
            if upstream_writer is None and not client_writer.is_closing():
                try:
                    client_writer.write(b"HTTP/1.1 502 Bad Gateway\r\nConnection: close\r\n\r\n")
                    await client_writer.drain()
                except Exception:
                    pass
        finally:
            self._close_writer(upstream_writer)
            self._close_writer(client_writer)
