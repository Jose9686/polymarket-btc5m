import json, os
LIVE = json.load(open(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'live_settings_2026-12-02.json')))
LIVE.update({"live": True, "mg_auto": True, "s2_live": True, "mg_ystop": False, "mg_late_wide": False})
