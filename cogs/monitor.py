import discord
from discord.ext import commands, tasks
from discord import app_commands
import json
import os
import asyncio
import threading
import time
from datetime import datetime
import config
import logging
from utils.scraper import OLXScraper

class MonitorCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.logger = logging.getLogger('monitor_cog')
        self.monitors = self.load_data(config.MONITORS_FILE, []) # List of dicts: {url, channel_id, user_id}
        self.seen_ids = self.load_data(config.SEEN_POSTS_FILE, set()) # Global seen set
        self.proxies = self.load_proxies()
        self.scraper = OLXScraper()
        self.threads = {}      # url -> threading.Thread
        self.stop_events = {}  # url -> threading.Event
        self.data_lock = threading.Lock()
        self.initialized_urls = set()  # URLs that have completed their first-run seed

        # Start monitoring threads for existing monitors
        self.bot.loop.create_task(self.start_initial_threads())

    async def start_initial_threads(self):
        # Wait for bot to be ready so it has an event loop
        await self.bot.wait_until_ready()
        for monitor in self.monitors:
            self.start_monitor_thread(monitor)
        print(f"Started {len(self.monitors)} monitoring threads.")

    def load_data(self, filename, default):
        if not os.path.exists(filename):
            return default
        try:
            with open(filename, 'r', encoding='utf-8') as f:
                data = json.load(f)
                if isinstance(default, set):
                    return set(data)
                return data
        except Exception:
            return default

    def save_data(self, filename, data):
        with self.data_lock:
            try:
                with open(filename, 'w', encoding='utf-8') as f:
                    if isinstance(data, set):
                        json.dump(list(data), f)
                    else:
                        json.dump(data, f, indent=4)
            except Exception as e:
                print(f"Error saving {filename}: {e}")

    def load_proxies(self):
        """Loads proxies from the proxies.txt file."""
        if not os.path.exists(config.PROXIES_FILE):
            return []
        try:
            with open(config.PROXIES_FILE, 'r', encoding='utf-8') as f:
                return [line.strip() for line in f if line.strip() and not line.strip().startswith('#')]
        except Exception as e:
            self.logger.error(f"Error loading proxies: {e}")
            return []

    def cog_unload(self):
        # Stop all threads
        for url, event in self.stop_events.items():
            event.set()
        
        # Wait for threads to finish (optional, but good practice)
        for url, thread in self.threads.items():
            thread.join(timeout=1.0)
            
        self.save_data(config.MONITORS_FILE, self.monitors)
        self.save_data(config.SEEN_POSTS_FILE, self.seen_ids)

    def start_monitor_thread(self, monitor):
        url = monitor['url']
        if url in self.threads and self.threads[url].is_alive():
            return # Already running
            
        stop_event = threading.Event()
        thread = threading.Thread(
            target=self.monitor_thread_entry, 
            args=(monitor, stop_event),
            name=f"Monitor-{url[:30]}",
            daemon=True
        )
        self.threads[url] = thread
        self.stop_events[url] = stop_event
        thread.start()

    def monitor_thread_entry(self, monitor, stop_event):
        """Main loop for the monitor thread."""
        url = monitor['url']
        poll_interval = config.POLL_INTERVAL
        
        print(f"Thread started for: {url}")
        
        # Create a single event loop for the lifetime of this thread
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        
        try:
            while not stop_event.is_set():
                try:
                    # Check the URL
                    loop.run_until_complete(self.check_url_threaded(monitor))
                except Exception as e:
                    print(f"Error checking {url} in thread: {e}")
                
                # Sleep between checks, checking stop_event periodically
                # We use a loop to allow quick response to stop_event
                for _ in range(poll_interval):
                    if stop_event.is_set():
                        break
                    time.sleep(1)
        finally:
            loop.close()
            print(f"Thread stopped for: {url}")

    async def check_url_threaded(self, monitor):
        """Async check logic designed to be run within the thread's own loop."""
        url = monitor['url']
        channel_id = monitor['channel_id']
        
        # Pick a random proxy for this check
        proxy = None
        if self.proxies:
            proxy = random.choice(self.proxies)

        # Fetch channel from main loop
        try:
            # Re-fetch channel to ensure it's still available in this thread's event loop
            try:
                channel = self.bot.get_channel(channel_id) or await self.bot.fetch_channel(channel_id)
            except Exception as e:
                self.logger.error(f"Error fetching channel {channel_id} for {url}: {e}")
                return

            if not channel:
                self.logger.error(f"Channel {channel_id} not found for {url}")
                return
        except Exception as e:
            self.logger.error(f"An unexpected error occurred while fetching channel {channel_id} for {url}: {e}")
            return

        # Fetch page
        self.logger.info(f"Checking URL: {url}" + (f" (using proxy)" if proxy else ""))
        html = await self.scraper.fetch_page(url, proxy=proxy)
        if not html:
            self.logger.warning(f"Failed to fetch HTML for: {url}")
            return

        ads = self.scraper.parse_ads(html)
        if not ads:
            self.logger.info(f"No regular ads found for: {url}")
            return

        self.logger.info(f"Found {len(ads)} regular ads for: {url}")

        is_first_run = url not in self.initialized_urls
        if is_first_run:
            self.initialized_urls.add(url)

        for ad in ads:
            ad_id = ad['id']
            
            with self.data_lock:
                is_seen = ad_id in self.seen_ids
                if not is_seen:
                    # Mark as seen immediately to prevent other threads from processing it
                    self.seen_ids.add(ad_id)
            
            if not is_seen and not is_first_run:
                # Schedule notification on the bot's main event loop (where Discord's aiohttp session lives)
                asyncio.run_coroutine_threadsafe(
                    self.fetch_and_notify_ad(ad, channel),
                    self.bot.loop
                )
                await asyncio.sleep(0.5)

        if is_first_run:
            self.logger.info(f"First run for {url}: seeded {len(ads)} existing ads. Will post new ones from next check.")

        # Periodic save of seen IDs (atomic enough)
        self.save_data(config.SEEN_POSTS_FILE, self.seen_ids)


    async def fetch_and_notify_ad(self, ad, channel):
        """Fetches individual ad details and sends a notification for a new ad."""
        try:
            # Fetch the individual page to get full details (description, parameters, etc)
            detail_html = await self.scraper.fetch_page(ad['url'])
            if detail_html:
                detailed_data = self.scraper.parse_individual_page(detail_html)
                
                # Safely merge data
                ignore_values = ["Brak tytułu", "Brak ceny", "Brak opisu", "Nieznana data", "Nieznana", "Użytkownik", "⭐⭐⭐⭐⭐ (0)"]
                for k, v in detailed_data.items():
                    if v and v not in ignore_values:
                        if isinstance(v, (list, dict, set)) and not v:
                            continue
                        ad[k] = v
                
            # Ensure we have an images list
            if not ad.get('images') and ad.get('image'):
                ad['images'] = [ad['image']]

            # Use current time for the embed timestamp
            ad['published_ts'] = int(datetime.now().timestamp())

            await self.send_notification(channel, ad)

        except Exception as e:
            self.logger.error(f"Error sending notification for ad {ad['id']}: {e}")


    async def send_notification(self, channel, ad):
        # Create a premium-looking embed
        title = ad.get('title', 'Brak tytułu')
        item_url = ad.get('url')
        
        embed = discord.Embed(
            title=title,
            url=item_url,
            color=config.EMBED_COLOR,
            timestamp=datetime.now()
        )
        
        params = ad.get('parameters', {})
        price = ad.get('price', 'Brak ceny')
        embed.add_field(name="💰 Price", value=f"**{price}**", inline=True)
        
        brand = ad.get('brand') or params.get('Marka') or params.get('Brand') or "Nieznana"
        embed.add_field(name="🏷️ Brand", value=brand, inline=True)
        
        model = params.get('Model') or "Nieznany"
        embed.add_field(name="🟦 Model", value=model, inline=True)
        
        condition = params.get('Technical condition') or params.get('Stan') or "Nieznany"
        embed.add_field(name="✨ Condition", value=condition, inline=True)
        
        published_ts = ad.get('published_ts')
        if not published_ts:
            # Fallback to the search page timestamp
            published_ts = ad.get('timestamp')
            
        if published_ts:
            published_val = f"<t:{int(published_ts)}:R>" 
        else:
            published_val = ad.get('added_at', 'Nieznana')
            
        embed.add_field(name="⏰ Published", value=published_val, inline=True)

        desc = ad.get('description', '')
        if desc and desc != "Brak opisu":
            desc = desc.replace('\n\n\n', '\n').strip()
            if len(desc) > 150: desc = desc[:150] + "..."
            embed.add_field(name="📝 Description", value=desc, inline=False)

        images = ad.get('images', [])
        embeds = []
        
        if images:
            embed.set_image(url=images[0])
            embeds.append(embed)
            for img_url in images[1:10]:
                extra_embed = discord.Embed(url=item_url)
                extra_embed.set_image(url=img_url)
                embeds.append(extra_embed)
        elif ad.get('image'):
            embed.set_image(url=ad['image'])
            embeds.append(embed)
        else:
            embeds.append(embed)

        embed.set_footer(text=f"OLX Monitor Bot • {datetime.now().strftime('%m/%d/%Y %I:%M %p')}")
        
        try:
            await channel.send(embeds=embeds)
        except Exception as e:
            print(f"Failed to send message: {e}")

    @app_commands.command(name="monitor-add", description="Add an OLX.pl URL to monitor items")
    @app_commands.describe(url="The OLX.pl search URL", channel="The channel to post notifications in")
    async def monitor_add(self, interaction: discord.Interaction, url: str, channel: discord.TextChannel = None):
        target_channel = channel or interaction.channel
        
        # Defer immediately to prevent interaction timeout
        await interaction.response.defer(ephemeral=True)
        
        try:
            # Initial check to populate seen IDs
            html = await self.scraper.fetch_page(url)
            if not html:
                await interaction.followup.send("Failed to fetch the URL. Please check if it's correct.", ephemeral=True)
                return

            ads = self.scraper.parse_ads(html)
            initial_count = len(ads)
            
            for ad in ads:
                self.seen_ids.add(ad['id'])
            
            new_monitor = {
                'url': url,
                'channel_id': target_channel.id,
                'user_id': interaction.user.id
            }
            
            self.monitors.append(new_monitor)
            self.save_data(config.MONITORS_FILE, self.monitors)
            self.save_data(config.SEEN_POSTS_FILE, self.seen_ids)
            
            # Start the thread for this URL
            self.start_monitor_thread(new_monitor)
            
            embed = discord.Embed(
                description=f"Started monitoring: [View Catalog]({url})\nInitial items found: {initial_count}\nPosting to: {target_channel.mention}",
                color=0x2ECC71
            )
            await interaction.followup.send(embed=embed)
        except Exception as e:
            await interaction.followup.send(f"An error occurred: {e}", ephemeral=True)

    @app_commands.command(name="monitor-list", description="List all active monitors")
    async def monitor_list(self, interaction: discord.Interaction):
        if not self.monitors:
            await interaction.response.send_message("There are no active monitors.")
            return

        description = ""
        for i, monitor in enumerate(self.monitors, 1):
            channel = self.bot.get_channel(monitor['channel_id'])
            channel_mention = channel.mention if channel else f"ID: {monitor['channel_id']}"
            status = "🟢 Running" if monitor['url'] in self.threads and self.threads[monitor['url']].is_alive() else "🔴 Stopped"
            description += f"{i}. [Catalog Link]({monitor['url']})\nChannel: {channel_mention} | {status}\n\n"

        embed = discord.Embed(
            title="Active OLX Monitors",
            description=description,
            color=config.EMBED_COLOR
        )
        await interaction.response.send_message(embed=embed)

    @app_commands.command(name="monitor-remove", description="Remove a monitor using a dropdown menu")
    async def monitor_remove(self, interaction: discord.Interaction):
        if not self.monitors:
            await interaction.response.send_message("There are no active monitors.", ephemeral=True)
            return

        options = []
        for i, monitor in enumerate(self.monitors):
            label = f"Monitor {i+1}"
            channel = self.bot.get_channel(monitor['channel_id'])
            value = str(i)
            description = f"Channel: #{channel.name if channel else monitor['channel_id']}"
            options.append(discord.SelectOption(label=label, value=value, description=description))

        select = discord.ui.Select(placeholder="Select a monitor to remove...", options=options)

        async def select_callback(select_interaction: discord.Interaction):
            index = int(select.values[0])
            removed = self.monitors.pop(index)
            
            # Stop the thread
            url = removed['url']
            if url in self.stop_events:
                self.stop_events[url].set()
                # We don't necessarily join here to avoid blocking interaction
            
            self.save_data(config.MONITORS_FILE, self.monitors)
            
            embed = discord.Embed(
                description=f"Removed monitor: [View Catalog]({removed['url']})",
                color=0x2ECC71
            )
            await select_interaction.response.send_message(embed=embed)

        select.callback = select_callback
        view = discord.ui.View()
        view.add_item(select)
        await interaction.response.send_message("Please select a monitor to remove:", view=view, ephemeral=True)

    @app_commands.command(name="help", description="Show this help message")
    async def help_command(self, interaction: discord.Interaction):
        embed = discord.Embed(
            title="OLX Bot Help",
            description="Here are all the available commands:\n\n"
                        "**Monitor Commands**\n"
                        "`/monitor-add <url> [channel]` - Add an OLX.pl URL to monitor items\n"
                        "`/monitor-list` - List all active monitors and their status\n"
                        "`/monitor-remove` - Remove a monitor using a dropdown menu\n\n"
                        "**General Commands**\n"
                        "`/help` - Show this help message\n\n"
                        "*Tip: Each URL is monitored in its own independent thread.*",
            color=config.EMBED_COLOR
        )
        await interaction.response.send_message(embed=embed)

async def setup(bot):
    await bot.add_cog(MonitorCog(bot))
