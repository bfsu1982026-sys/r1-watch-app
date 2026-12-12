# R1 Watch Console

One repository, two ways to use the watch (messages, battery, firmware, clock, Find Phone) and headphones.

## Phone (Android, Chrome)
`index.html` is the phone app. Host it with GitHub Pages, open the link in Chrome, press **Find & connect watch**.
Songs: pair your headphones in Android Bluetooth settings, then pick songs on the page.
Only the phone and the watch need to be near each other. Nothing else has to be running.

## Laptop (Windows)
`ble_app.py` is the laptop app. It scans Low Energy and classic Bluetooth devices (headphones, earphones), talks to the watch, and plays songs.

    py -m pip install bleak aiohttp
    py ble_app.py

The watch accepts one connection at a time. Close GloryFit and the other device before connecting.
