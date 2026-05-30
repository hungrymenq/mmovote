"""Check vote count before/after voting"""
import os, time
os.environ['HEADLESS'] = 'true'
from selenium import webdriver
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.chrome.service import Service

options = Options()
options.add_argument('--headless=new')
options.add_argument('--no-sandbox')
options.add_argument('--disable-gpu')
options.add_argument('--disable-dev-shm-usage')
options.add_argument('--window-size=1280,720')
options.add_argument('--disable-blink-features=AutomationControlled')
options.add_experimental_option('excludeSwitches', ['enable-automation'])
options.add_experimental_option('useAutomationExtension', False)
options.binary_location = '/data/data/com.termux/files/usr/lib/chromium/chrome'
service = Service(executable_path='/data/data/com.termux/files/usr/bin/chromedriver')
driver = webdriver.Chrome(service=service, options=options)

def js(script, *args):
    return driver.execute_script(script, *args)

# Login
driver.get('https://all.mmotop.ru/users/sign_in')
time.sleep(4)
driver.find_element('id', 'user_email').send_keys('saneagordon@gmail.com')
driver.find_element('id', 'user_password').send_keys('447890446959')
js("document.querySelector('input[name=sign_in]').click()")
time.sleep(4)

# Vote page
driver.get('https://all.mmotop.ru/servers/29150/votes/new')
time.sleep(4)

# Get vote count before
votes_before = js("""
    var body = document.body.innerText;
    var match = body.match(/(\\d+)\\s*\\n\\s*1\\./);
    if (match) return parseInt(match[1]);
    // Try any large number near the top
    var nums = body.match(/(\\d{4,6})/g);
    return nums ? nums[0] : 'unknown';
""")
print(f'Vote count BEFORE: {votes_before}')

# Solve QapTcha
js("""
    var slider = document.querySelector('.Slider');
    if (!slider) return;
    var dist = arguments[0];
    var rect = slider.getBoundingClientRect();
    var sx=rect.left+rect.width/2, sy=rect.top+rect.height/2;
    slider.dispatchEvent(new MouseEvent('mousedown',{bubbles:true,view:window,clientX:sx,clientY:sy,button:0,buttons:1}));
    for(var i=1;i<=20;i++){
        document.dispatchEvent(new MouseEvent('mousemove',{bubbles:true,view:window,clientX:sx+(dist*(i/20)),clientY:sy+(Math.random()-0.5)*4,button:0,buttons:1}));
    }
    document.dispatchEvent(new MouseEvent('mouseup',{bubbles:true,view:window,clientX:sx+dist,clientY:sy,button:0,buttons:1}));
""", 260)
time.sleep(2)

qaptcha = js("return (document.querySelector('.QapTcha input[type=hidden]')||{}).value||'EMPTY'")
print(f'QapTcha token: {qaptcha}')

# Fill nickname
field = js("""
    var inputs = document.querySelectorAll('#new_vote input[type=text]');
    for(var i=0;i<inputs.length;i++){if(inputs[i].name.startsWith('vote[')){inputs[i].value='hungryy'; return 'OK';}}
    return 'FAIL';
""")
print(f'Nickname field: {field}')

# Click vote button
js("document.getElementById('check_vote_form').click();")
print('Button clicked, waiting...')
time.sleep(10)

url = driver.current_url
text = driver.find_element('tag name','body').text[:500]
print(f'URL: {url}')
print(f'Text: {text}')

# Check for success indicators
source = driver.page_source.lower()
for kw in ['голос принят','уже голосовали','вы сможете проголосовать','alert-success']:
    if kw in source:
        idx = source.index(kw)
        print(f'  KEYWORD FOUND: "{kw}" at pos {idx}')

# Get vote count after
votes_after = js("""
    var body = document.body.innerText;
    var match = body.match(/(\\d+)\\s*\\n\\s*1\\./);
    if (match) return parseInt(match[1]);
    var nums = body.match(/(\\d{4,6})/g);
    return nums ? nums[0] : 'unknown';
""")
print(f'Vote count AFTER: {votes_after}')

# Print all alerts/flash messages
alerts = js("""
    var els = document.querySelectorAll('.alert, .flash, .alert-danger, .alert-success, .error, .notice, .flash-error, .flash-success');
    var out = [];
    els.forEach(function(e){
        if(e.offsetParent !== null || e.style.display !== 'none') out.push(e.innerText);
    });
    return out.join(' | ');
""")
print(f'Alerts: {alerts}')

driver.quit()
