# LANovo Hub preview

This branch is intended for a separate Arcane preview project. Point Git Sync at this branch and select `compose.yaml` with Sync Files enabled. Use Build & Deploy after setting the project environment.

Set `HA_URL`, `HA_ACCESS_TOKEN`, and `HUB_LAN_NETWORKS` in Arcane. Keep credentials out of Git. The preview defaults to port 8021. Set `HUB_PORT` or `HUB_BIND_ADDRESS` if needed for a separate LAN deployment.

Optional environment settings include `HUB_CAMERA_ENTITIES`, `HUB_CALENDAR_ENTITIES`, and `HUB_MUSIC_ASSISTANT_URL`. Keep the service on the LAN.

Set addresses on the display under **Settings → Web apps**. A display can save its own address, hide an app, or use the server default. Set shared defaults with `HUB_NAVIDROME_URL` and `HUB_JELLYFIN_URL`. Use a separate origin that permits embedding by the Hub and any Home Assistant page containing it. Use HTTPS for the app when the Hub uses HTTPS. Tap the hidden left-edge control or swipe it to the right to close the full-screen player.

Set `HUB_NEWS_FEEDS` to a JSON array to replace the built-in News sources. Each item needs a `name`, an HTTPS RSS `url`, and `audio` set to `true` for a podcast or `false` for headlines. Use public feeds you trust because the Hub server fetches them. Each display can toggle and reorder the configured sources under **News → Sources**.

For reminders that can announce while the dashboard is closed, assign each display a dedicated Home Assistant to-do list that supports due dates and times. Set `HUB_REMINDER_LISTS` to comma-separated `<Home Assistant device ID>=todo.<list>` pairs. The Hub uses one list and one discovered voice satellite per device and stores delivery receipts in the `reminder-data` volume. Unassigned displays continue to store reminders in their browser. Existing browser reminders stay local.

On a recognized LANovo display, open the Hub over trusted HTTPS, then open **Settings → Photo Frame & Ambient Display → Immich connection**. Enter the Immich HTTPS address and an API key with album read, asset read, and asset view permissions. Choose up to eight albums and select **Immich Photo Frame** as the idle mode. The key is stored per display in the Hub’s persistent data volume, masked at entry and omitted from settings responses. The Hub serves preview-sized images. For shared server defaults, set `HUB_IMMICH_URL`, `HUB_IMMICH_API_KEY`, `HUB_IMMICH_ALBUMS`, and `HUB_IMMICH_DISPLAYS`.
