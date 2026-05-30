"""Test real vote outcome - check if votes actually count"""
import os, time
os.environ['HEADLESS'] = 'true'
from selenium import webdriver
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.common.by import By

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

def js(s, *args):
    return driver.execute_script(s, *args)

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

print(f'Page: {driver.current_url}')
print(f'Title: {driver.title}')

# Check how many votes we already have on the page
initial_info = js("""
    var el = document.querySelector('.vote_block, .rating, .votes-count, [class*=vote]');
    return el ? el.innerText.substring(0,200) : 'no vote info found';
""")
print(f'Initial vote info: {initial_info}')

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

qaptcha = js("return (document.querySelector('.QapTcha input[type=hidden]')||{}).value||''")
print(f'QapTcha: {qaptcha}')

# Fill nickname
field_name = js("""
    var inputs = document.querySelectorAll('#new_vote input[type=text]');
    for(var i=0;i<inputs.length;i++){if(inputs[i].name.startsWith('vote['))return inputs[i].name;}
    return null;
""")
js("document.querySelector('#new_vote input[name=\"' + arguments[0] + '\"]').value = 'hungryy';", field_name)
print(f'Nickname filled: {field_name}')

# Try BOTH methods of submission
# 1. First try clicking the button
print('Method 1: Clicking vote button...')
js("document.getElementById('check_vote_form').click();")
time.sleep(6)

url_after = driver.current_url
print(f'URL after click: {url_after}')

# Check page
body = driver.page_source.lower()
for kw in ['голос принят','уже голосовали','вы сможете проголосовать','alert-danger','error','ошибк']:
    if kw in body:
        idx = body.index(kw)
        print(f'  Found: "{kw}" -> ...{body[max(0,idx-50):idx+80]}...')

# Check if we're on same page or redirected
if '/create/' in url_after or url_after != driver.current_url:
    print(f'Redirect detected!')
    
# Look for any error/success flash messages
flash = js("""
    var alerts = document.querySelectorAll('.alert, .flash, .alert-danger, .alert-success, .alert-info, .error-message, .notice');
    var result = [];
    alerts.forEach(function(a){
        if(a.style.display !== 'none') result.push({text: a.innerText, class: a.className});
    });
    return JSON.stringify(result);
""")
print(f'Flash messages: {flash}')

# Try method 2: submit the form directly
print('\\nMethod 2: Submitting form directly...')
# Navigate back if needed
if '/create/' not in driver.current_url:
    driver.get(driver.current_url)
    time.sleep(3)
    # Solve QapTcha again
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
    js("document.querySelector('#new_vote input[name=\"' + arguments[0] + '\"]').value = 'hungryy';", field_name)
    js("document.getElementById('new_vote').submit();")
    time.sleep(6)
    print(f'URL after form submit: {driver.current_url}')
    body2 = driver.page_source.lower()
    for kw in ['голос принят','уже голосовали','вы сможете проголосовать']:
        if kw in body2:
            idx = body2.index(kw)
            print(f'  Found: "{kw}" -> ...{body2[max(0,idx-50):idx+80]}...')
    flash2 = js("""
        var alerts = document.querySelectorAll('.alert, .flash, .alert-danger, .alert-success');
        var result = [];
        alerts.forEach(function(a){if(a.style.display!=='none')result.push({text:a.innerText,'class':a.className});});
        return JSON.stringify(result);
    """)
    print(f'Flash messages: {flash2}')

driver.quit()
