"""
Gemini OCR helper to recognize promo codes from forum screenshots.
"""
import base64
import logging
import re
import requests
from typing import Optional

import config

logger = logging.getLogger("mmovote.gemini_ocr")


def extract_promo_from_image(image_path: str) -> Optional[str]:
    """
    Sends an image to Google Gemini Flash API to extract the 16-character promo code.
    """
    if not config.GEMINI_API_KEY:
        logger.warning('GEMINI_API_KEY is not configured в .env file.')
        raise ValueError("GEMINI_API_KEY не настроен в файле .env.")

    try:
        # Read and encode image to base64
        with open(image_path, "rb") as image_file:
            img_data = base64.b64encode(image_file.read()).decode("utf-8")

        # Determine mime type
        mime_type = "image/jpeg"
        if image_path.lower().endswith(".png"):
            mime_type = "image/png"
        elif image_path.lower().endswith(".webp"):
            mime_type = "image/webp"

        # Request details
        url = (
            "https://generativelanguage.googleapis.com/v1beta/models/"
            f"{config.GEMINI_MODEL}:generateContent"
        )
        
        prompt = (
            "Найди на этой картинке спрятанный водяными знаками 16-символьный промокод, "
            "состоящий из заглавных латинских букв и цифр. Он читается слева направо, построчно. "
            "Верни ТОЛЬКО сам 16-значный промокод без пробелов, без тире и без каких-либо лишних символов или пояснений. "
            "Пример формата: B9JRJ2Y4DDU37SM6. Если промокода нет, напиши ERROR."
        )

        payload = {
            "contents": [
                {
                    "parts": [
                        {"text": prompt},
                        {
                            "inlineData": {
                                "mimeType": mime_type,
                                "data": img_data
                            }
                        }
                    ]
                }
            ]
        }

        logger.info(f'Sending image {image_path} на Gemini API...')
        response = requests.post(
            url,
            params={"key": config.GEMINI_API_KEY},
            json=payload,
            timeout=30,
        )
        
        if response.status_code != 200:
            logger.error(f'Gemini API returned status code {response.status_code}: {response.text}')
            raise Exception(f"Gemini API Error (Status {response.status_code})")

        resp_json = response.json()
        
        # Extract text response from Gemini structure
        try:
            candidates = resp_json.get("candidates", [])
            if not candidates:
                logger.warning('No candidates returned from Gemini API')
                return None
                
            text = candidates[0]["content"]["parts"][0]["text"].strip()
            logger.info(f'Gemini OCR response: {text}')
            
            # Clean up the output using regex to find 16-character alphanumeric sequence
            # Usually only uppercase characters and digits are expected
            match = re.search(r"[A-Z0-9]{16}", text.upper())
            if match:
                return match.group(0)
            
            # Try matching with some minor errors (e.g. O instead of 0 or vice versa, but usually Gemini is correct)
            # Just return cleaned text if it's close to 16 characters
            cleaned = re.sub(r"[^A-Z0-9]", "", text.upper())
            if len(cleaned) == 16:
                return cleaned

            logger.warning(f'Could not find 16-char promo в Gemini response: {text}')
            return None

        except (KeyError, IndexError) as parse_err:
            logger.error(f'Не удалось parse Gemini response: {parse_err}. Response was: {resp_json}')
            return None

    except Exception as e:
        logger.error(f'Exception during Gemini OCR: {e}')
        raise e
