# LANovo Hub preview

This branch is intended for a separate Arcane preview project. Point Git Sync at this branch and select `compose.yaml` with Sync Files enabled. Use Build & Deploy after setting the project environment.

Set `HA_URL`, `HA_ACCESS_TOKEN`, and `HUB_LAN_NETWORKS` in Arcane. Keep credentials out of Git. The preview defaults to port 8021. Set `HUB_PORT` or `HUB_BIND_ADDRESS` if needed for a separate LAN deployment.

Optional environment settings include `HUB_CAMERA_ENTITIES`, `HUB_CALENDAR_ENTITIES`, and `HUB_MUSIC_ASSISTANT_URL`. Keep the service on the LAN.
