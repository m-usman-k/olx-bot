import cloudscraper
import json
from bs4 import BeautifulSoup
import re
import asyncio
from datetime import datetime
import logging
import codecs

import random

class OLXScraper:
    def __init__(self):
        self.user_agents = [
            'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/121.0.0.0 Safari/537.36',
            'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/121.0.0.0 Safari/537.36',
            'Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:122.0) Gecko/20100101 Firefox/122.0',
            'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/121.0.0.0 Safari/537.36',
            'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36 Edg/120.0.0.0',
            'Mozilla/5.0 (iPhone; CPU iPhone OS 17_2_1 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.2 Mobile/15E148 Safari/604.1'
        ]
        self.logger = logging.getLogger('olx_scraper')
        # Persistent scraper session to maintain cookies
        self.scraper = cloudscraper.create_scraper(
            browser={
                'browser': 'chrome',
                'platform': 'windows',
                'desktop': True
            }
        )
        self.headers = self.get_headers()

    def get_headers(self, referer="https://www.google.com/"):
        return {
            'User-Agent': random.choice(self.user_agents),
            'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8,application/signed-exchange;v=b3;q=0.7',
            'Accept-Language': 'pl-PL,pl;q=0.9,en-US;q=0.8,en;q=0.7',
            'Referer': referer,
            'Upgrade-Insecure-Requests': '1',
            'Sec-Fetch-Dest': 'document',
            'Sec-Fetch-Mode': 'navigate',
            'Sec-Fetch-Site': 'cross-site',
            'Sec-Fetch-User': '?1',
            'Cache-Control': 'max-age=0',
        }

    async def fetch_page(self, url, proxy=None):
        # Prevent parameter duplication and ensure created_at:desc
        if 'search%5Border%5D' not in url and 'search[order]' not in url:
            separator = '&' if '?' in url else '?'
            url += f"{separator}search[order]=created_at:desc"
        
        loop = asyncio.get_event_loop()
        try:
            # Randomly update User-Agent occasionally
            if random.random() < 0.2:
                self.headers['User-Agent'] = random.choice(self.user_agents)

            proxies = None
            if proxy:
                proxies = {'http': proxy, 'https': proxy}

            response = await loop.run_in_executor(
                None, 
                lambda: self.scraper.get(url, headers=self.headers, timeout=15, proxies=proxies)
            )
            
            # 202 can sometimes contain the HTML in high-load scenarios or specific JS challenges
            if response.status_code in [200, 202]:
                return response.text
            else:
                self.logger.error(f"Failed to fetch {url}, status code: {response.status_code}")
                if response.status_code == 403:
                    self.logger.error(f"Access forbidden (403). Ensure Node.js is installed.")
                return None
        except Exception as e:
            self.logger.error(f"Exception fetching {url}: {e}")
            return None

    def parse_ads(self, html):
        ads = []
        if not html: return ads
        
        # Strategy 1: Use window state JSON (most reliable)
        try:
            start_markers = [
                'window.__PRERENDERED_STATE__',
                'window.__STATE__',
                'window.__INITIAL_STATE__',
                'window.__INIT_CONFIG__'
            ]
            
            start_pos = -1
            found_marker = ""
            for marker in start_markers:
                start_pos = html.find(marker)
                if start_pos != -1:
                    found_marker = marker
                    break
            
            if start_pos != -1:
                content_after = html[start_pos + len(found_marker):].lstrip()
                # Skip the '=' sign and any surrounding whitespace
                if content_after.startswith('='):
                    content_after = content_after[1:].lstrip()

                json_raw = None
                is_string_literal = False

                if content_after.startswith('"'):
                    # Scan forward skipping escaped characters to find the true closing quote
                    i = 1
                    while i < len(content_after):
                        if content_after[i] == '\\':
                            i += 2  # skip escaped character
                            continue
                        if content_after[i] == '"':
                            break
                        i += 1
                    json_raw = content_after[1:i]  # content between the outer quotes
                    is_string_literal = True
                elif content_after.startswith('{') or content_after.startswith('['):
                    end_pos = content_after.find(';')
                    json_raw = content_after[:end_pos].strip() if end_pos != -1 else content_after
                    is_string_literal = False

                if json_raw:
                    try:
                        if is_string_literal:
                            # It's a JS string, so we need to decode escapes
                            try:
                                json_str = codecs.decode(json_raw, 'unicode_escape')
                            except Exception:
                                json_str = json_raw.replace('\\"', '"').replace('\\\\', '\\')
                        else:
                            json_str = json_raw

                        data = json.loads(json_str)
                        
                        # Navigate the nested JSON structure
                        raw_ads = []
                        if 'listing' in data:
                            if 'listing' in data['listing'] and 'ads' in data['listing']['listing']:
                                raw_ads = data['listing']['listing']['ads']
                            elif 'ads' in data['listing']:
                                raw_ads = data['listing']['ads']
                        elif 'props' in data and 'pageProps' in data['props'] and 'ads' in data['props']['pageProps']:
                            raw_ads = data['props']['pageProps']['ads']
                        
                        if raw_ads:
                            for ad in raw_ads:
                                if ad.get('isPromoted') or ad.get('featured'):
                                    continue

                                ad_id = str(ad.get('id', ''))
                                if not ad_id: continue
                                
                                # Extract actual post time from JSON
                                created_str = ad.get('lastRefreshTime') or ad.get('createdTime') or ad.get('validToDate')
                                published_ts = 0
                                if created_str:
                                    try:
                                        from datetime import timezone
                                        # OLX format: "2024-01-15T10:29:00+01:00"
                                        dt = datetime.fromisoformat(created_str)
                                        if dt.tzinfo is not None:
                                            published_ts = int(dt.astimezone(timezone.utc).timestamp())
                                        else:
                                            published_ts = int(dt.timestamp())
                                    except Exception:
                                        pass

                                ads.append({
                                    'id': ad_id,
                                    'title': ad.get('title'),
                                    'price': ad.get('price', {}).get('displayValue', 'Brak ceny'),
                                    'url': ad.get('url'),
                                    'image': ad.get('photos', [None])[0] if ad.get('photos') else None,
                                    'location': ad.get('location', {}).get('cityName', 'Polska'),
                                    'timestamp': datetime.now().timestamp(),
                                    'published_ts': published_ts
                                })
                            
                            if ads:
                                self.logger.info(f"Successfully parsed {len(ads)} regular ads from JSON.")
                                return ads
                    except Exception as e:
                        self.logger.warning(f"JSON extract/parse error: {e}")
        except Exception as e:
            self.logger.warning(f"Unexpected error in JSON parsing strategy: {e}")

        # Strategy 2: Fallback to DOM parsing (Thunder / Modern OLX structure)
        self.logger.info("JSON state not found or empty. Falling back to DOM parsing.")
        try:
            try:
                soup = BeautifulSoup(html, 'lxml')
            except Exception:
                soup = BeautifulSoup(html, 'html.parser')

            # Search for cards with data-cy="l-card" or data-testid="l-card"
            cards = soup.find_all('div', attrs={'data-cy': 'l-card'})
            if not cards:
                cards = soup.find_all('div', attrs={'data-testid': 'l-card'})
            if not cards:
                # Last ditch effort for any card-like elements
                cards = soup.find_all('div', class_=re.compile(r'card'))

            for card in cards:
                try:
                    # Skip promoted ads - they usually have a different background or specific badge
                    card_text = card.get_text()
                    if 'Wyróżnione' in card_text or 'Promowane' in card_text:
                        continue
                    
                    # 1. ID
                    ad_id = card.get('id')
                    
                    # 2. Link / URL
                    link = card.find('a', href=True)
                    if not link: continue
                    url = link['href']
                    if not url.startswith('http'):
                        url = 'https://www.olx.pl' + url
                    
                    if not ad_id:
                        ad_id = self.extract_id(url)
                    if not ad_id: continue

                    # 3. Title
                    title_elem = card.find('h4') or card.find('h6')
                    title = title_elem.get_text().strip() if title_elem else "Brak tytułu"
                    
                    # 4. Price
                    price_elem = card.find(attrs={'data-testid': 'ad-price'})
                    price = price_elem.get_text().strip() if price_elem else "Brak ceny"
                    
                    # 5. Location & Date
                    location_date_elem = card.find(attrs={'data-testid': 'location-date'})
                    location_date = location_date_elem.get_text().strip() if location_date_elem else ""
                    location = location_date.split(' - ')[0] if ' - ' in location_date else location_date
                    
                    # 6. Image
                    image_elem = card.find('img')
                    image = None
                    if image_elem:
                        # Collect all potential image sources
                        candidates = []
                        
                        # High priority: srcset 
                        srcset = image_elem.get('srcset')
                        if srcset:
                            # e.g., "url1 150w, url2 200w"
                            candidates.extend([part.strip().split(' ')[0] for part in srcset.split(',')])
                            
                        # Medium priority: lazy loading source
                        if image_elem.get('data-src'):
                            candidates.append(image_elem.get('data-src'))
                            
                        # Low priority: standard src
                        if image_elem.get('src'):
                            candidates.append(image_elem.get('src'))
                            
                        # Find the first valid candidate that isn't a placeholder
                        for cand in candidates:
                            if not cand: continue
                            if 'no_thumbnail' in cand or 'data:image' in cand or 'placeholder' in cand:
                                continue
                            
                            # Valid image found
                            image = cand
                            if image.startswith('/'):
                                image = 'https://www.olx.pl' + image
                            if image.startswith('http'):
                                break
                            else:
                                image = None

                    ads.append({

                        'id': str(ad_id),
                        'title': title,
                        'price': price,
                        'url': url,
                        'image': image,
                        'location': location,
                        'timestamp': datetime.now().timestamp()
                    })
                except Exception as e:
                    continue

            # Fetch lazy-loaded images from JSON-LD if missing
            try:
                # Find all JSON-LD scripts
                json_ld_scripts = soup.find_all('script', type='application/ld+json')
                url_to_image = {}
                for script in json_ld_scripts:
                    if not script.string: continue
                    try:
                        ld_data = json.loads(script.string)
                        # Check if it's the Product/Offers aggregate
                        if ld_data.get('@type') == 'Product' and 'offers' in ld_data:
                            offers = ld_data['offers'].get('offers', [])
                            for offer in offers:
                                offer_url = offer.get('url')
                                offer_images = offer.get('image')
                                if offer_url and offer_images and isinstance(offer_images, list) and len(offer_images) > 0:
                                    # Normalize URL by removing query parameters
                                    norm_url = offer_url.split('?')[0]
                                    url_to_image[norm_url] = offer_images[0]
                    except json.JSONDecodeError:
                        continue
                
                # Apply JSON-LD images to ads missing their thumb
                for ad in ads:
                    if not ad.get('image') and ad.get('url'):
                        norm_ad_url = ad['url'].split('?')[0]
                        if norm_ad_url in url_to_image:
                            ad['image'] = url_to_image[norm_ad_url]
            except Exception as e:
                self.logger.warning(f"Error parsing JSON-LD for fallback images: {e}")

            if not ads:
                self.logger.warning("DOM fallback also failed to find ads.")
                # Save debug HTML if both strategies failed
                try:
                    with open('debug_olx.html', 'w', encoding='utf-8') as f:
                        f.write(html)
                except Exception: pass
        except Exception as e:
            self.logger.error(f"Critical error in DOM parsing: {e}")

        return ads

    def parse_individual_page(self, html):
        """Extracts detailed information from an individual OLX item page."""
        if not html: return {}
        
        try:
            soup = BeautifulSoup(html, 'html.parser')
        except Exception:
            soup = BeautifulSoup(html, 'lxml')

        data = {}

        # 1. Title
        title_elem = soup.find('h1', attrs={'data-cy': 'ad_title'})
        if not title_elem:
            title_elem = soup.find('h1')
        data['title'] = title_elem.get_text().strip() if title_elem else "Brak tytułu"

        # 2. Price
        price_elem = soup.find('h3', class_='css-yauxmy')
        if not price_elem:
            price_elem = soup.find('h3', attrs={'data-nx-name': 'H3', 'class': 'css-yauxmy'})
        data['price'] = price_elem.get_text().strip() if price_elem else "Brak ceny"

        # 3. Description
        desc_elem = soup.find('div', attrs={'data-testid': 'ad_description'})
        if desc_elem:
            content_div = desc_elem.find('div', class_='css-19duwlz')
            data['description'] = content_div.get_text(separator='\n').strip() if content_div else desc_elem.get_text(separator='\n').strip()
        else:
            data['description'] = "Brak opisu"

        # 4. Parameters
        params = {}
        param_container = soup.find('div', attrs={'data-testid': 'ad-parameters-container'})
        if param_container:
            param_elems = param_container.find_all('p', class_='css-13x8d99')
            for p in param_elems:
                text = p.get_text().strip()
                if ':' in text:
                    key, val = text.split(':', 1)
                    params[key.strip()] = val.strip()
                else:
                    params[text] = True
        data['parameters'] = params

        # 5. Added At - for relative time
        added_elem = soup.find('span', attrs={'data-testid': 'ad-posted-at'})
        data['added_at'] = added_elem.get_text().strip() if added_elem else "Nieznana data"

        # 6. User/Seller
        user_elem = soup.find('h4', attrs={'data-testid': 'user-profile-user-name'})
        data['seller'] = user_elem.get_text().strip() if user_elem else "Użytkownik"

        # 8. Brand (from breadcrumbs if missing in parameters)
        brand = params.get('Marka') or params.get('Brand')
        if not brand:
            breadcrumbs = soup.find('ol', attrs={'data-testid': 'breadcrumbs'})
            if breadcrumbs:
                items = breadcrumbs.find_all('li', attrs={'data-testid': 'breadcrumb-item'})
                if len(items) >= 4:
                    brand = items[3].get_text().strip()
        data['brand'] = brand or "Nieznana"

        # 9. Reviews (often not in initial HTML, using placeholder)
        data['reviews'] = "⭐⭐⭐⭐⭐ (0)"

        # 7. Images (Galeria)
        images = []
        # Try swiper slides first (often contain the full gallery)
        slides = soup.find_all('div', attrs={'data-testid': 'ad-photo'})
        for slide in slides:
            img = slide.find('img')
            if img:
                src = img.get('srcset') or img.get('src')
                if src:
                    if ',' in src:
                        # Take the highest resolution one from srcset
                        parts = src.split(',')
                        src = parts[-1].strip().split(' ')[0]
                    if src and src.startswith('/'):
                        src = 'https://www.olx.pl' + src
                    if src and src.startswith('http') and src not in images:
                        images.append(src)
        
        # Fallback to any swiper images
        if len(images) < 2:
            for img in soup.find_all('img', attrs={'data-testid': 'swiper-image'}):
                src = img.get('src')
                if src and src.startswith('/'):
                    src = 'https://www.olx.pl' + src
                if src and src.startswith('http') and src not in images:
                    images.append(src)

        data['images'] = images

        # 10. Unix Timestamp extraction from text
        data['published_ts'] = self._parse_olx_date(data['added_at'])

        return data

    def _parse_olx_date(self, date_str):
        """Converts OLX date strings like 'dzisiaj o 13:48' or 'today at 6:20 PM' to Unix timestamp."""
        now = datetime.now()
        try:
            date_str = date_str.lower()
            # Handle "today" / "dzisiaj"
            if "dzisiaj" in date_str or "today" in date_str:
                time_match = re.search(r'(\d{1,2})[:.](\d{2})', date_str)
                if time_match:
                    h, m = map(int, time_match.groups())
                    # Check for PM/AM
                    if "pm" in date_str and h < 12: h += 12
                    elif "am" in date_str and h == 12: h = 0
                    return int(now.replace(hour=h, minute=m, second=0, microsecond=0).timestamp())
            
            # Handle "yesterday" / "wczoraj"
            if "wczoraj" in date_str or "yesterday" in date_str:
                from datetime import timedelta
                yesterday = now - timedelta(days=1)
                time_match = re.search(r'(\d{1,2})[:.](\d{2})', date_str)
                if time_match:
                    h, m = map(int, time_match.groups())
                    if "pm" in date_str and h < 12: h += 12
                    elif "am" in date_str and h == 12: h = 0
                    return int(yesterday.replace(hour=h, minute=m, second=0, microsecond=0).timestamp())

        except Exception as e:
            self.logger.warning(f"Failed to parse date string '{date_str}': {e}")
        
        # If it's not today/yesterday, we treat it as an old post (timestamp 0)
        # This prevents old ads from bypassing the NEW_POST_THRESHOLD
        return 0 

    def extract_id(self, url):
        match = re.search(r'ID([a-zA-Z0-9]+)', url)
        if match:
            return match.group(1)
        match = re.search(r'-([0-9]{8,12})\.html', url)
        if match:
            return match.group(1)
        return None
