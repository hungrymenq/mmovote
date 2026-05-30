"""Check actual vote count on mmotop.ru server page"""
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
options.binary_location = '/data/data/com.termux/files/usr/lib/chromium/chrome'
service = Service(executable_path='/data/data/com.termux/files/usr/bin/chromedriver')
driver = webdriver.Chrome(service=service, options=options)

# Go directly to server page (no login needed)
driver.get('https://all.mmotop.ru/en/servers/29150')
time.sleep(8)

# Get the vote/rating section
text = driver.find_element('tag name', 'body').text
print('=== SERVER PAGE ===')
print(text[:1500])

# Look for vote count patterns  
import re
for pattern in [r'(\d+)\s*votes', r'(\d+)\s*голос', r'rating.*?(\d+)', r'(\d+)\s*\(.*?vote', r'Votes:\s*(\d+)', r'Голоса:\s*(\d+)']:
    m = re.search(pattern, text, re.IGNORECASE)
    if m:
        print(f'  Match: {pattern} -> {m.group(1)}')

driver.quit()
