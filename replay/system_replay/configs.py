"""Every idea from Nov 25 - Dec 2 as a switch on top of the live build (2026-12-02-l). name -> (settings changes, extra patches)."""
from live import LIVE

HOLD_ONLY = {"mg_recover": False, "mg_rebal": False, "mg_chopsell_win": False, "mg_spike_sell": False, "mg_spike": False}

ABLATIONS = {
    "live": ({}, {}),
    "inst62_on_gated": ({"mg_inst62": True}, {}),
    "inst62_on_nogates": ({"mg_inst62": True, "mg_inst62_prev": False, "mg_inst62_trend": False}, {}),
    "fast_adapt_off": ({"mg_fast_adapt": False}, {}),
    "cap80_off": ({"mg_cap80": False}, {}),
    "spike_switch_off": ({"mg_spike": False}, {}),
    "chopsell_off": ({"mg_chopsell_win": False}, {}),
    "reentry_off": ({}, {"reentry": False}),
    "be_first_off": ({"mg_be_first": False}, {}),
    "rebal_bot_off": ({"mg_rebal": False}, {}),
    "plock_off": ({"mg_plock": False}, {}),
    "wod_size_off": ({"mg_wod_size": False}, {}),
    "hold_only": (HOLD_ONLY, {}),
    "one_switch": ({}, {"one_switch": True}),
    "skip_mid_off": ({"mg_skip_mid": False}, {}),
    "overbuy_on": ({"mg_overbuy": True}, {}),
    "spike_sell_off": ({"mg_spike_sell": False}, {}),
    "late_chop_on": ({"mg_late_chop": True}, {}),
    "late_wide_70": ({"mg_late_wide": True}, {"late_wide_lo": 0.70}),
    "late_wide_80": ({"mg_late_wide": True}, {"late_wide_lo": 0.80}),
    "late_wide_90": ({"mg_late_wide": True}, {"late_wide_lo": 0.90}),
    "ystop_on": ({"mg_ystop": True}, {}),
    "s2_2pct": ({"s2_pct": 2.0, "s2_cap_stakes": 5}, {}),
    "late_calm_05": ({}, {"late_calm_z": 0.5}),
    "steps_cap": ({}, {"steps_cap": True}),
    "late_off": ({"mg_late": False}, {}),
    "tune_off": ({"mg_tune": False}, {}),
    "late_after4": ({}, {"late_after4": True}),
    "s2_any": ({}, {"s2_any": True}),
    "late4_s2_any": ({}, {"late_after4": True, "s2_any": True}),
    # second pass (the owner 09:19Z "redo all of my failed ideas"), sides = the whole system's side
    "no_max_stake": ({"mg_max_pct": None, "mg_max": 1000.0}, {}),
    "prewin_spike_skip": ({}, {"prewin_skip": True, "prewin_bps": 10}),
    "wod_block": ({}, {"wod_block": True}),
    "hold85_rule": ({}, {"hold85": True}),
    "switch_stop_30s": ({}, {"switch_stop": 30.0}),
    "chop_pause_sell_on": ({"mg_chopsell": True}, {}),
    "fast75_off": ({"mg_fast75": False}, {}),
    # coordinator's list, the owner "Backtest" 10:33Z
    "rec_flat_2x": ({}, {"rec_flat": 2.0}),
    "half_stakes": ({"mg_start_pct": 0.5, "mg_max_pct": 10.0, "mg_goal_pct": 0.5}, {"open_pct": 0.5}),
    "fix4_combined": ({"mg_start_pct": 0.5, "mg_max_pct": 10.0, "mg_goal_pct": 0.5},
                      {"open_pct": 0.5, "one_switch": True, "late_calm_z": 0.5, "rec_flat": 2.0, "steps_cap": True}),
    # the owner 10:46Z: the whale ideas inside the system (trade tape only; no wallet ids in the data)
    "whale_veto": ({}, {"whale": "veto"}),
    "whale_confirm": ({}, {"whale": "confirm"}),
    # the owner 11:24Z "if it's choppy we should have skipped them": no new Auto window after a choppy last 5 windows
    "auto_chop_skip_20": ({}, {"auto_chop_k": 20}),
    "auto_chop_skip_28": ({}, {"auto_chop_k": 28}),
    # chop thread 12:23Z: when the chop pause binds the 75c switch (live = always, LATE_CHOP_SEC 300), and a freeze
    "chop75_never": ({}, {"late_chop_sec": 0.0}),
    "chop75_from_400": ({}, {"late_chop_sec": 60.0}),
    "chop75_from_330": ({}, {"late_chop_sec": 90.0}),
    "chop75_from_300": ({}, {"late_chop_sec": 120.0}),
    "chop_freeze": ({}, {"freeze": True}),
    # lab thread 12:45Z (#583 late reversal): no switches or bot buys after 4:00, sells still allowed
    "no_switch_after_400": ({}, {"no_buy_after4": True}),
    # chop thread 14:27Z: buy caps per window (steps_cap counts Auto's own buys, as #554)
    "max_2_buys": ({"mg_steps": 2}, {"steps_cap": True}),
    "max_3_buys": ({"mg_steps": 3}, {"steps_cap": True}),
    "max_4_buys": ({"mg_steps": 4}, {"steps_cap": True}),
    # coordinator 14:43Z: no switches late while BTC sits within a few bps of the target
    "late_near_60s_2bps": ({}, {"late_near_sec": 60.0, "late_near_bps": 2.0}),
    "late_near_60s_3bps": ({}, {"late_near_sec": 60.0, "late_near_bps": 3.0}),
    "late_near_30s_2bps": ({}, {"late_near_sec": 30.0, "late_near_bps": 2.0}),
    # loss review 1630z 12-02 (spike switch ping-pong in fast chop)
    "spike_max1": ({}, {"spike_max1": True}),
    "spike_noback": ({}, {"spike_noback": True}),
}


def make(changes, extra):
    s = dict(LIVE)
    s.update(changes)
    return s, dict(extra)
