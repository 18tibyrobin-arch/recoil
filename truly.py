import threading
import uvicorn
from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, Field
import json
import math
import os
import random
import socket
import time



from mouse.makcu import makcu_controller

CONFIG_DIR = os.path.join(os.path.dirname(__file__), 'configs')
os.makedirs(CONFIG_DIR, exist_ok=True)

DEFAULT_CONFIG_FILE = "r6.json"
CONFIG_FILE = os.path.join(CONFIG_DIR, DEFAULT_CONFIG_FILE)
SETTINGS_FILE = os.path.join(os.path.dirname(__file__), 'settings.json')

BASE_DPI = 800.0
BASE_SENS_V = 4.0
BASE_SENS_H = 4.0
BASE_ADS_1X = 60.0
BASE_ADS_ACOG = 67.0
BASE_ADS_MIXED = (BASE_ADS_1X + BASE_ADS_ACOG) / 2.0

ADS_MODES = {
    "standard": (BASE_ADS_MIXED, 50.0),
    "standard_1x": (BASE_ADS_1X, 50.0),
    "standard_acog": (BASE_ADS_ACOG, 50.0),
    "author": (1.0, 1.0),
    "custom": (BASE_ADS_MIXED, None),
}

DEFAULT_SETTINGS = {
    "dpi": 1200,
    "sens_vertical": 4.0,
    "sens_horizontal": 4.0,
    "ads_mode": "standard",
    "ads_custom": 50.0,
    "scale_by_dpi": False,
    "humanize_enabled": True,
    "humanize_strength": 0.35,
    "humanize_ramp_ms": 15,
}

class SensitivitySettings(BaseModel):
    dpi: int = Field(default=1200, ge=100, le=30000)
    sens_vertical: float = Field(default=4.0, gt=0, le=100)
    sens_horizontal: float = Field(default=4.0, gt=0, le=100)
    ads_mode: str = Field(default="standard")
    ads_custom: float = Field(default=50.0, gt=0, le=200)
    scale_by_dpi: bool = Field(default=False)

class HumanizationSettings(BaseModel):
    humanize_enabled: bool = Field(default=True)
    humanize_strength: float = Field(default=0.35, ge=0.0, le=1.0)
    humanize_ramp_ms: int = Field(default=15, ge=0, le=150)

class AppSettings(SensitivitySettings, HumanizationSettings):
    pass

def read_settings():
    settings = dict(DEFAULT_SETTINGS)
    if os.path.exists(SETTINGS_FILE):
        try:
            with open(SETTINGS_FILE, 'r') as f:
                loaded = json.load(f)
            if isinstance(loaded, dict):
                validated = AppSettings(**{**settings, **loaded})
                return validated.model_dump()
        except Exception as e:
            print(f"[SETTINGS] Error reading settings: {e}")
    return settings

def write_settings(settings):
    try:
        with open(SETTINGS_FILE, 'w') as f:
            json.dump(settings, f, indent=4)
    except OSError as e:
        print(f"[SETTINGS] Error writing settings: {e}")

def is_r6_config(config_file):
    return (config_file or "").lower().startswith("r6")

def compute_scaling(settings, config_file):
    """Compute (v_scale, h_scale) multipliers relative to the R6 author's baseline."""
    dpi_scale = (BASE_DPI / settings["dpi"]) if settings.get("scale_by_dpi") else 1.0
    if not is_r6_config(config_file):
        return dpi_scale, dpi_scale

    sens_v_scale = BASE_SENS_V / settings["sens_vertical"]
    sens_h_scale = BASE_SENS_H / settings["sens_horizontal"]

    ads_mode = settings.get("ads_mode", "standard")
    if ads_mode == "custom":
        ads_scale = BASE_ADS_MIXED / settings["ads_custom"]
    else:
        author_ads, user_ads = ADS_MODES.get(ads_mode, ADS_MODES["standard"])
        ads_scale = author_ads / user_ads

    return sens_v_scale * ads_scale * dpi_scale, sens_h_scale * ads_scale * dpi_scale

class GunConfig(BaseModel):
    gun_name: str = Field(..., min_length=1, max_length=50, pattern=r'^[a-zA-Z0-9_\- ]+$')
    pull_down_value: float = Field(..., ge=0, le=300)
    horizontal_value: float = Field(default=0, ge=-300, le=300)
    horizontal_delay_ms: int = Field(default=500, ge=0, le=5000)
    horizontal_duration_ms: int = Field(default=2000, ge=0, le=10000)

def get_config_path(filename):
    return os.path.join(CONFIG_DIR, filename)

def read_configs(config_file=None):
    if config_file is None:
        config_file = DEFAULT_CONFIG_FILE
    config_path = get_config_path(config_file)
    if not os.path.exists(config_path):
        return {}
    try:
        with open(config_path, 'r') as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError) as e:
        print(f"[CONFIG] Error reading configs: {e}")
        return {}

def write_configs(configs, config_file=None):
    if config_file is None:
        config_file = DEFAULT_CONFIG_FILE
    config_path = get_config_path(config_file)
    try:
        with open(config_path, 'w') as f:
            json.dump(configs, f, indent=4)
    except OSError as e:
        print(f"[CONFIG] Error writing configs: {e}")

def list_config_files():
    try:
        files = [f for f in os.listdir(CONFIG_DIR) if f.endswith('.json')]
        return sorted(files)
    except OSError:
        return []

def create_config_file(filename):
    if not filename.endswith('.json'):
        filename = filename + '.json'
    filepath = get_config_path(filename)
    if os.path.exists(filepath):
        raise HTTPException(status_code=400, detail="Config file already exists.")
    try:
        with open(filepath, 'w') as f:
            json.dump({}, f)
        return filename
    except OSError as e:
        raise HTTPException(status_code=500, detail=f"Failed to create config file: {e}")

def delete_config_file(filename):
    if filename == DEFAULT_CONFIG_FILE:
        raise HTTPException(status_code=400, detail="Cannot delete default config.")
    filepath = get_config_path(filename)
    if not os.path.exists(filepath):
        raise HTTPException(status_code=404, detail="Config file not found.")
    try:
        os.remove(filepath)
        return True
    except OSError as e:
        raise HTTPException(status_code=500, detail=f"Failed to delete config file: {e}")

VALID_TOGGLE_BUTTONS = ["MMB", "M4", "M5"]

class AppState:
    def __init__(self):
        self.active_pull_down_value = 1.0
        self.active_horizontal_value = 0.0
        self.horizontal_delay_ms = 500
        self.horizontal_duration_ms = 2000
        self.is_enabled = False
        self.toggle_button = "M5"
        self.current_config_file = DEFAULT_CONFIG_FILE
        self.sensitivity = read_settings()
        self.lock = threading.Lock()

    def set_active_value(self, value):
        with self.lock:
            self.active_pull_down_value = value

    def get_active_value(self):
        with self.lock:
            return self.active_pull_down_value

    def set_horizontal_value(self, value):
        with self.lock:
            self.active_horizontal_value = value

    def get_horizontal_value(self):
        with self.lock:
            return self.active_horizontal_value

    def set_horizontal_delay(self, ms):
        with self.lock:
            self.horizontal_delay_ms = max(0, min(5000, ms))

    def get_horizontal_delay(self):
        with self.lock:
            return self.horizontal_delay_ms

    def set_horizontal_duration(self, ms):
        with self.lock:
            self.horizontal_duration_ms = max(0, min(10000, ms))

    def get_horizontal_duration(self):
        with self.lock:
            return self.horizontal_duration_ms

    def get_enabled(self):
        with self.lock:
            return self.is_enabled

    def toggle_enabled(self):
        with self.lock:
            self.is_enabled = not self.is_enabled
            return self.is_enabled

    def set_toggle_button(self, button):
        with self.lock:
            if button in VALID_TOGGLE_BUTTONS:
                self.toggle_button = button
                return self.toggle_button
            return None

    def get_toggle_button(self):
        with self.lock:
            return self.toggle_button

    def set_current_config_file(self, filename):
        with self.lock:
            if not filename.endswith('.json'):
                filename = filename + '.json'
            self.current_config_file = filename
            return filename

    def get_current_config_file(self):
        with self.lock:
            return self.current_config_file

    def get_sensitivity(self):
        with self.lock:
            return {
                "dpi": self.sensitivity["dpi"],
                "sens_vertical": self.sensitivity["sens_vertical"],
                "sens_horizontal": self.sensitivity["sens_horizontal"],
                "ads_mode": self.sensitivity["ads_mode"],
                "ads_custom": self.sensitivity["ads_custom"],
                "scale_by_dpi": self.sensitivity["scale_by_dpi"],
            }

    def update_sensitivity(self, new_settings):
        with self.lock:
            self.sensitivity.update(new_settings)
            write_settings(self.sensitivity)
            return dict(self.sensitivity)

    def get_humanization(self):
        with self.lock:
            return {
                "humanize_enabled": self.sensitivity["humanize_enabled"],
                "humanize_strength": self.sensitivity["humanize_strength"],
                "humanize_ramp_ms": self.sensitivity["humanize_ramp_ms"],
            }

    def update_humanization(self, new_humanization):
        with self.lock:
            self.sensitivity.update(new_humanization)
            write_settings(self.sensitivity)
            return {
                "humanize_enabled": self.sensitivity["humanize_enabled"],
                "humanize_strength": self.sensitivity["humanize_strength"],
                "humanize_ramp_ms": self.sensitivity["humanize_ramp_ms"],
            }

    def get_scaling_factors(self):
        with self.lock:
            return compute_scaling(self.sensitivity, self.current_config_file)

    def get_status(self):
        with self.lock:
            v_scale, h_scale = compute_scaling(self.sensitivity, self.current_config_file)
            return {
                "is_enabled": self.is_enabled,
                "toggle_button": self.toggle_button,
                "pull_down": self.active_pull_down_value,
                "horizontal": self.active_horizontal_value,
                "horizontal_delay_ms": self.horizontal_delay_ms,
                "horizontal_duration_ms": self.horizontal_duration_ms,
                "current_config_file": self.current_config_file,
                "sensitivity": dict(self.sensitivity),
                "humanization": {
                    "humanize_enabled": self.sensitivity["humanize_enabled"],
                    "humanize_strength": self.sensitivity["humanize_strength"],
                    "humanize_ramp_ms": self.sensitivity["humanize_ramp_ms"],
                },
                "scaling": {"v": round(v_scale, 4), "h": round(h_scale, 4)},
            }

app_state = AppState()

from contextlib import asynccontextmanager

@asynccontextmanager
async def lifespan(app):
    thread = threading.Thread(target=mouse_control_loop, daemon=True)
    thread.start()
    yield

app = FastAPI(lifespan=lifespan)

class Humanizer:
    """Applies dt-compensated Ornstein-Uhlenbeck modulation and bounded drift jitter."""

    def __init__(self, rng=None):
        self.rng = rng or random.Random()
        self.ou_y = 0.0
        self.ou_x = 0.0
        self.drift_y = 0.0
        self.drift_x = 0.0
        self.acc_y = 0.0
        self.acc_x = 0.0
        self.burst_ramp_ms = 0.0

    def reset(self, ramp_in_ms=0):
        self.ou_y = max(-1.0, min(1.0, self.rng.gauss(0.0, 0.45)))
        self.ou_x = max(-1.0, min(1.0, self.rng.gauss(0.0, 0.45)))
        self.drift_y = 0.0
        self.drift_x = 0.0
        self.acc_y = 0.0
        self.acc_x = 0.0
        if ramp_in_ms > 0:
            self.burst_ramp_ms = max(0.0, ramp_in_ms * self.rng.uniform(0.7, 1.3))
        else:
            self.burst_ramp_ms = 0.0

    def next_sleep_s(self, enabled, strength):
        if not enabled or strength <= 0.0:
            return 0.01
        jitter_sigma = 0.20 * strength
        factor = max(0.55, min(1.65, 1.0 + self.rng.gauss(0.0, jitter_sigma)))
        return 0.01 * factor

    def _update_ou(self, value, dt_s, tau_s):
        decay = math.exp(-dt_s / tau_s)
        diff = math.sqrt(max(0.0, 1.0 - decay * decay))
        return max(-2.5, min(2.5, value * decay + diff * self.rng.gauss(0.0, 1.0)))

    def step(self, base_y, base_x, dt_s, hold_ms, enabled, strength, horiz_active):
        dt_clamped = max(0.002, min(0.05, dt_s))
        dt_units = dt_clamped / 0.01

        if not enabled or strength <= 0.0:
            if base_y > 0:
                self.acc_y += base_y * dt_units
                y_move = round(self.acc_y)
                self.acc_y -= y_move
            else:
                y_move = 0
                self.acc_y = 0.0

            if horiz_active and base_x != 0:
                self.acc_x += base_x * dt_units
                x_move = round(self.acc_x)
                self.acc_x -= x_move
            else:
                x_move = 0
                self.acc_x = 0.0

            self.drift_y = 0.0
            self.drift_x = 0.0
            return x_move, y_move

        if self.burst_ramp_ms > 0.0 and hold_ms < self.burst_ramp_ms:
            ramp = 0.45 + 0.55 * (hold_ms / self.burst_ramp_ms)
        else:
            ramp = 1.0

        ideal_y = max(0.0, base_y) * dt_units * ramp
        if ideal_y > 0.0:
            self.ou_y = self._update_ou(self.ou_y, dt_clamped, 0.07)
            amp_y = 0.22 * strength
            noise_y = ideal_y * (amp_y * self.ou_y)
            correction_y = -0.22 * self.drift_y * min(dt_units, 2.0)
            y_step = max(0.0, ideal_y + noise_y + correction_y)

            self.acc_y += y_step
            y_move = round(self.acc_y)
            self.acc_y -= y_move
            self.drift_y += (y_move - ideal_y)
        else:
            y_move = 0
            self.acc_y = 0.0
            self.drift_y = 0.0

        ideal_x = (base_x * dt_units * ramp) if horiz_active else 0.0
        if ideal_x != 0.0 or ideal_y > 0.0:
            self.ou_x = self._update_ou(self.ou_x, dt_clamped, 0.09)
            tremor_amp = min(0.45, 0.022 * max(0.0, base_y)) * strength * dt_units
            prop_amp = 0.25 * strength * abs(ideal_x)
            noise_x = (prop_amp + tremor_amp) * self.ou_x
            correction_x = -0.24 * self.drift_x * min(dt_units, 2.0)
            x_step = ideal_x + noise_x + correction_x

            self.acc_x += x_step
            x_move = round(self.acc_x)
            self.acc_x -= x_move
            self.drift_x += (x_move - ideal_x)
        else:
            x_move = 0
            self.acc_x = 0.0
            self.drift_x = 0.0

        return x_move, y_move


def mouse_control_loop():
    makcu_controller.StartButtonListener()
    toggle_was_pressed = False
    lmb_hold_start = None
    humanizer = Humanizer()
    last_tick = time.perf_counter()
    while True:
        if not makcu_controller.is_connected():
            time.sleep(0.5)
            makcu_controller.connect()
            humanizer.reset(0)
            last_tick = time.perf_counter()
            continue

        now_perf = time.perf_counter()
        dt_s = now_perf - last_tick
        last_tick = now_perf

        btn = app_state.get_toggle_button()
        toggle_pressed = makcu_controller.get_button_state(btn)
        if toggle_pressed and not toggle_was_pressed:
            app_state.toggle_enabled()
        toggle_was_pressed = toggle_pressed

        lmb_down = makcu_controller.get_button_state("LMB")
        hum = app_state.get_humanization()
        hum_enabled = hum["humanize_enabled"]
        hum_strength = hum["humanize_strength"]

        if app_state.get_enabled() and lmb_down:
            if lmb_hold_start is None:
                lmb_hold_start = now_perf
                humanizer.reset(hum["humanize_ramp_ms"] if hum_enabled else 0)

            v_scale, h_scale = app_state.get_scaling_factors()
            base_y = (app_state.get_active_value() * v_scale) / 5.0

            hold_ms = (now_perf - lmb_hold_start) * 1000.0
            delay = app_state.get_horizontal_delay()
            duration = app_state.get_horizontal_duration()
            horiz_active = hold_ms >= delay and (duration == 0 or hold_ms <= delay + duration)
            base_x = (app_state.get_horizontal_value() * h_scale) / 5.0

            x_move, y_move = humanizer.step(
                base_y, base_x, dt_s, hold_ms, hum_enabled, hum_strength, horiz_active
            )

            if y_move != 0 or x_move != 0:
                makcu_controller.simple_move_mouse(x_move, y_move)
        else:
            lmb_hold_start = None
            humanizer.reset(0)

        time.sleep(humanizer.next_sleep_s(hum_enabled, hum_strength))

@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    await websocket.accept()
    try:
        while True:
            data = await websocket.receive_text()
            try:
                msg = json.loads(data)
                params = {
                    "pull_down": ("active_value", float),
                    "horizontal": ("horizontal_value", float),
                    "horizontal_delay_ms": ("horizontal_delay", int),
                    "horizontal_duration_ms": ("horizontal_duration", int)
                }
                
                for key, (method, converter) in params.items():
                    if key in msg:
                        value = converter(msg[key])
                        method = getattr(app_state, f"set_{method}")
                        method(value)
            except (json.JSONDecodeError, ValueError, TypeError):
                pass
    except WebSocketDisconnect:
        pass

@app.get("/status", response_class=JSONResponse)
async def get_status():
    return app_state.get_status()

@app.post("/toggle", response_class=JSONResponse)
async def toggle_status():
    is_enabled = app_state.toggle_enabled()
    return {"is_enabled": is_enabled}

class ToggleButtonConfig(BaseModel):
    button: str

@app.post("/toggle-button", response_class=JSONResponse)
async def set_toggle_button(config: ToggleButtonConfig):
    result = app_state.set_toggle_button(config.button)
    if result is None:
        raise HTTPException(status_code=400, detail=f"Invalid button. Must be one of: {VALID_TOGGLE_BUTTONS}")
    return {"toggle_button": result}

class ConfigFileRequest(BaseModel):
    filename: str

@app.get("/config-files", response_class=JSONResponse)
async def get_config_files():
    return {
        "files": list_config_files(),
        "current": app_state.get_current_config_file()
    }

@app.post("/config-files", response_class=JSONResponse)
async def create_config_file_action(req: ConfigFileRequest):
    filename = create_config_file(req.filename)
    return {"message": f"Config file '{filename}' created.", "files": list_config_files()}

@app.post("/config-files/switch", response_class=JSONResponse)
async def switch_config_file(req: ConfigFileRequest):
    filename = req.filename
    if not filename.endswith('.json'):
        filename = filename + '.json'
    filepath = get_config_path(filename)
    if not os.path.exists(filepath):
        raise HTTPException(status_code=404, detail="Config file not found.")
    app_state.set_current_config_file(filename)
    return {"current_config_file": filename, "guns": read_configs(filename)}

@app.delete("/config-files/{filename}", response_class=JSONResponse)
async def delete_config_file_action(filename: str):
    delete_config_file(filename)
    return {"message": "Config file deleted.", "files": list_config_files()}

@app.get("/sensitivity", response_class=JSONResponse)
async def get_sensitivity():
    v_scale, h_scale = app_state.get_scaling_factors()
    current_file = app_state.get_current_config_file()
    return {
        "settings": app_state.get_sensitivity(),
        "scaling": {"v": round(v_scale, 4), "h": round(h_scale, 4)},
        "r6_active": is_r6_config(current_file),
        "current_config_file": current_file,
    }

@app.post("/sensitivity", response_class=JSONResponse)
async def update_sensitivity(req: SensitivitySettings):
    if req.ads_mode not in ADS_MODES:
        raise HTTPException(status_code=400, detail=f"Invalid ADS mode. Must be one of: {list(ADS_MODES.keys())}")
    saved = app_state.update_sensitivity(req.model_dump())
    v_scale, h_scale = app_state.get_scaling_factors()
    current_file = app_state.get_current_config_file()
    return {
        "message": "Sensitivity settings saved.",
        "settings": saved,
        "scaling": {"v": round(v_scale, 4), "h": round(h_scale, 4)},
        "r6_active": is_r6_config(current_file),
        "current_config_file": current_file,
    }

@app.get("/humanization", response_class=JSONResponse)
async def get_humanization():
    return app_state.get_humanization()

@app.post("/humanization", response_class=JSONResponse)
async def update_humanization(req: HumanizationSettings):
    saved = app_state.update_humanization(req.model_dump())
    return {"message": "Humanization settings saved.", "humanization": saved}

@app.get("/configs", response_class=JSONResponse)
async def get_configs():
    return read_configs(app_state.get_current_config_file())

@app.post("/configs", response_class=JSONResponse)
async def create_config(config: GunConfig):
    current_file = app_state.get_current_config_file()
    configs = read_configs(current_file)
    configs[config.gun_name] = {
        "pull_down": config.pull_down_value,
        "horizontal": config.horizontal_value,
        "horizontal_delay_ms": config.horizontal_delay_ms,
        "horizontal_duration_ms": config.horizontal_duration_ms,
    }
    write_configs(configs, current_file)
    return {"message": "Config saved successfully."}

@app.delete("/configs/{gun_name}", response_class=JSONResponse)
async def delete_config(gun_name: str):
    current_file = app_state.get_current_config_file()
    configs = read_configs(current_file)
    if gun_name not in configs:
        raise HTTPException(status_code=404, detail="Config not found.")
    del configs[gun_name]
    write_configs(configs, current_file)
    return {"message": "Config deleted successfully."}
    
@app.get("/", response_class=HTMLResponse)
async def get():
    return """
    <!DOCTYPE html>
    <html>
    <head>
        <meta charset="utf-8">
        <title>Truly</title>
        <meta name="viewport" content="width=device-width, initial-scale=1">
        <style>
            @import url('https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&display=swap');

            * { margin: 0; padding: 0; box-sizing: border-box; }

            body {
                font-family: 'Inter', sans-serif;
                background: #0f0f0f;
                color: #e0e0e0;
                min-height: 100vh;
                display: flex;
                justify-content: center;
                padding: 40px 16px;
            }

            .container {
                max-width: 440px;
                width: 100%;
                animation: fadeInUp 0.5s ease-out;
            }

            @keyframes fadeInUp {
                from { opacity: 0; transform: translateY(20px); }
                to { opacity: 1; transform: translateY(0); }
            }

            @keyframes pulse {
                0%, 100% { box-shadow: 0 0 0 0 rgba(99, 255, 150, 0.4); }
                50% { box-shadow: 0 0 20px 4px rgba(99, 255, 150, 0.15); }
            }

            @keyframes pulseOff {
                0%, 100% { box-shadow: 0 0 0 0 rgba(255, 80, 80, 0.3); }
                50% { box-shadow: 0 0 20px 4px rgba(255, 80, 80, 0.1); }
            }

            h1 {
                font-size: 2.4em;
                font-weight: 700;
                letter-spacing: -1px;
                color: #fff;
                margin-bottom: 32px;
                text-align: center;
            }

            .card {
                background: #1a1a1a;
                border: 1px solid #2a2a2a;
                border-radius: 12px;
                padding: 20px;
                margin-bottom: 12px;
                transition: border-color 0.3s ease, transform 0.2s ease;
            }

            .card:hover {
                border-color: #3a3a3a;
                transform: translateY(-1px);
            }

            .card-label {
                font-size: 0.75em;
                font-weight: 600;
                text-transform: uppercase;
                letter-spacing: 1px;
                color: #666;
                margin-bottom: 12px;
            }

            #toggle-btn {
                width: 100%;
                padding: 16px;
                border: 2px solid #2a2a2a;
                border-radius: 10px;
                font-size: 1.1em;
                font-weight: 600;
                font-family: 'Inter', sans-serif;
                cursor: pointer;
                transition: all 0.3s ease;
                background: #1a1a1a;
                color: #888;
                letter-spacing: 0.5px;
            }

            #toggle-btn.enabled {
                background: linear-gradient(135deg, #0a2a12, #0f3318);
                border-color: #2d6b3f;
                color: #63ff96;
                animation: pulse 2s infinite;
            }

            #toggle-btn.disabled {
                background: linear-gradient(135deg, #2a0f0f, #331414);
                border-color: #6b2d2d;
                color: #ff5050;
                animation: pulseOff 2s infinite;
            }

            #toggle-btn:active { transform: scale(0.98); }

            .toggle-row {
                display: flex;
                align-items: center;
                justify-content: center;
                gap: 8px;
                margin-top: 12px;
                font-size: 0.8em;
                color: #555;
            }

            select, input[type="text"], .field-input {
                background: #111;
                border: 1px solid #2a2a2a;
                border-radius: 8px;
                color: #e0e0e0;
                padding: 10px 12px;
                font-size: 0.9em;
                font-family: 'Inter', sans-serif;
                outline: none;
                transition: border-color 0.2s ease;
            }

            select:focus, input[type="text"]:focus, .field-input:focus {
                border-color: #555;
            }

            .form-grid {
                display: grid;
                grid-template-columns: 1fr 1fr;
                gap: 8px;
                margin-bottom: 8px;
            }

            .field-group {
                display: flex;
                flex-direction: column;
                gap: 4px;
            }

            .field-label {
                font-size: 0.72em;
                color: #777;
                font-weight: 500;
            }

            .checkbox-row {
                display: flex;
                align-items: center;
                gap: 8px;
                margin-top: 8px;
                font-size: 0.8em;
                color: #999;
                cursor: pointer;
            }

            .scale-badge {
                background: #15221a;
                border: 1px solid #294d34;
                color: #63ff96;
                padding: 6px 10px;
                border-radius: 6px;
                font-size: 0.78em;
                margin-top: 10px;
                text-align: center;
            }

            select { cursor: pointer; }

            #toggle-button-select {
                background: #111;
                border: 1px solid #2a2a2a;
                border-radius: 6px;
                color: #999;
                padding: 4px 8px;
                font-size: 1em;
                font-family: 'Inter', sans-serif;
            }

            #configs-dropdown { width: 100%; }

            .slider-hint {
                font-size: 0.75em;
                color: #555;
                margin-top: 8px;
            }

            .delay-unit {
                font-size: 0.45em;
                color: #666;
                font-weight: 400;
                margin-left: 2px;
            }

            .number-input {
                background: transparent;
                border: 1px solid transparent;
                border-radius: 6px;
                color: #fff;
                font-size: 2em;
                font-weight: 700;
                font-family: 'Inter', sans-serif;
                width: 100%;
                text-align: left;
                padding: 0 4px;
                margin-bottom: 8px;
                outline: none;
                -moz-appearance: textfield;
                transition: border-color 0.2s ease, background 0.2s ease;
            }

            .number-input::-webkit-outer-spin-button,
            .number-input::-webkit-inner-spin-button {
                -webkit-appearance: none;
                margin: 0;
            }

            .number-input:hover { border-color: #333; }
            .number-input:focus { border-color: #555; background: #111; }

            .number-row {
                display: flex;
                align-items: baseline;
                gap: 4px;
            }

            .number-row .number-input { width: auto; flex: 0 0 auto; }

            input[type="range"] {
                -webkit-appearance: none;
                appearance: none;
                width: 100%;
                height: 6px;
                border-radius: 3px;
                background: #2a2a2a;
                outline: none;
                transition: background 0.2s;
            }

            input[type="range"]::-webkit-slider-thumb {
                -webkit-appearance: none;
                appearance: none;
                width: 20px;
                height: 20px;
                border-radius: 50%;
                background: #fff;
                cursor: pointer;
                box-shadow: 0 0 8px rgba(255,255,255,0.2);
                transition: transform 0.15s ease, box-shadow 0.15s ease;
            }

            input[type="range"]::-webkit-slider-thumb:hover {
                transform: scale(1.2);
                box-shadow: 0 0 12px rgba(255,255,255,0.35);
            }

            input[type="range"]::-moz-range-thumb {
                width: 20px;
                height: 20px;
                border-radius: 50%;
                background: #fff;
                cursor: pointer;
                border: none;
            }

            .btn {
                padding: 10px 18px;
                border: 1px solid #2a2a2a;
                border-radius: 8px;
                font-size: 0.85em;
                font-weight: 500;
                font-family: 'Inter', sans-serif;
                cursor: pointer;
                transition: all 0.2s ease;
                background: #1a1a1a;
                color: #ccc;
            }

            .btn:hover {
                background: #222;
                border-color: #444;
                transform: translateY(-1px);
            }

            .btn:active { transform: translateY(0) scale(0.98); }

            .btn-save {
                background: #1a1a2e;
                border-color: #2d2d6b;
                color: #8888ff;
            }
            .btn-save:hover { background: #22224a; border-color: #4444aa; }

            .btn-delete {
                background: #2a1010;
                border-color: #5a2020;
                color: #ff6666;
            }
            .btn-delete:hover { background: #3a1515; border-color: #7a3030; }

            .info-wrap {
                display: flex;
                align-items: center;
                gap: 8px;
            }

            .info-icon {
                position: relative;
                display: inline-flex;
                align-items: center;
                justify-content: center;
                width: 18px;
                height: 18px;
                border-radius: 50%;
                border: 1px solid #444;
                color: #666;
                font-size: 0.7em;
                font-weight: 700;
                cursor: help;
                flex-shrink: 0;
            }

            .info-icon .tooltip {
                display: none;
                position: absolute;
                bottom: calc(100% + 8px);
                left: 50%;
                transform: translateX(-50%);
                background: #222;
                border: 1px solid #3a3a3a;
                border-radius: 8px;
                padding: 8px 12px;
                font-size: 1.1em;
                font-weight: 400;
                color: #bbb;
                white-space: nowrap;
                z-index: 10;
            }

            .info-icon:hover .tooltip { display: block; }

            .save-row {
                display: flex;
                gap: 8px;
            }

            .save-row input[type="text"] { flex: 1; }

            .btn-overwrite {
                background: #1a1e2a;
                border-color: #2d3d6b;
                color: #88aaff;
            }
            .btn-overwrite:hover { background: #222a4a; border-color: #4466aa; }

            .card:nth-child(2) { animation: fadeInUp 0.5s ease-out 0.05s both; }
            .card:nth-child(3) { animation: fadeInUp 0.5s ease-out 0.1s both; }
            .card:nth-child(4) { animation: fadeInUp 0.5s ease-out 0.15s both; }
            .card:nth-child(5) { animation: fadeInUp 0.5s ease-out 0.2s both; }
            .card:nth-child(6) { animation: fadeInUp 0.5s ease-out 0.25s both; }
            .card:nth-child(7) { animation: fadeInUp 0.5s ease-out 0.3s both; }
            .card:nth-child(8) { animation: fadeInUp 0.5s ease-out 0.35s both; }
            .card:nth-child(9) { animation: fadeInUp 0.5s ease-out 0.4s both; }

            .tabs { display: flex; gap: 0; margin-bottom: 16px; border-radius: 8px; overflow: hidden; border: 1px solid #2a2a2a; }
            .tab { flex: 1; padding: 12px; background: #1a1a1a; border: none; color: #666; font-size: 0.9em; font-weight: 500; font-family: 'Inter', sans-serif; cursor: pointer; transition: all 0.2s ease; }
            .tab:hover { background: #222; }
            .tab.active { background: #2a2a2a; color: #fff; }

            .tab-content { display: none; }
            .tab-content.active { display: block; }

            .config-file-row { display: flex; gap: 8px; align-items: center; }
            .config-file-row select { flex: 1; }
            .current-badge { 
                background: #2a2a1a; 
                border: 1px solid #4a4a2a; 
                color: #aaaa44; 
                padding: 4px 8px; 
                border-radius: 4px; 
                font-size: 0.75em;
                margin-left: 8px;
            }
        </style>
    </head>
    <body>
        <div class="container">
            <div class="info-wrap" style="justify-content:center;margin-bottom:32px;">
                <h1 style="margin-bottom:0;">truly</h1>
                <span class="info-icon">i<span class="tooltip">All values are for flash hider + vertical grip</span></span>
            </div>

            <div class="card">
                <div class="card-label">Status</div>
                <button id="toggle-btn">LOADING</button>
                <div class="toggle-row">
                    <span>Toggle key</span>
                    <select id="toggle-button-select">
                        <option value="MMB">Middle Mouse</option>
                        <option value="M4">M4 (Side Back)</option>
                        <option value="M5" selected>M5 (Side Forward)</option>
                    </select>
                </div>
            </div>

            <div class="tabs">
                <button class="tab active" data-tab="recoil">Recoil</button>
                <button class="tab" data-tab="settings">Settings</button>
            </div>

            <div id="tab-recoil" class="tab-content active">
            <div class="card">
                <div class="card-label">Vertical (Pull-down)</div>
                <input type="number" class="number-input" id="slider-value" value="1" min="0" max="300" step="0.001">
                <input type="range" min="0" max="300" value="1" id="recoil-slider">
                <div class="slider-hint" id="v-effective-hint"></div>
            </div>

            <div class="card">
                <div class="card-label">Horizontal (Side-to-side)</div>
                <input type="number" class="number-input" id="horizontal-value" value="0" min="-300" max="300" step="0.001">
                <input type="range" min="-300" max="300" value="0" id="horizontal-slider">
                <div class="slider-hint">Negative = left, Positive = right, 0 = off <span id="h-effective-hint"></span></div>
            </div>

            <div class="card">
                <div class="card-label">Horizontal Delay</div>
                <div class="number-row"><input type="number" class="number-input" id="delay-value" value="500" min="0" max="5000"><span class="delay-unit">ms</span></div>
                <input type="range" min="0" max="5000" step="1" value="500" id="delay-slider">
                <div class="slider-hint">How long LMB is held before horizontal kicks in</div>
            </div>

            <div class="card">
                <div class="card-label">Horizontal Duration</div>
                <div class="number-row"><input type="number" class="number-input" id="duration-value" value="2000" min="0" max="10000"><span class="delay-unit">ms</span></div>
                <input type="range" min="0" max="10000" step="1" value="2000" id="duration-slider">
                <div class="slider-hint">How long horizontal lasts (0 = forever)</div>
            </div>
            </div>

            <div id="tab-settings" class="tab-content">
            <div class="card">
                <div class="card-label">Game Config <span class="current-badge" id="current-config-badge"></span></div>
                <div class="config-file-row">
                    <select id="config-files-dropdown"></select>
                </div>
                <div class="config-file-row" style="margin-top:8px;">
                    <input type="text" id="new-config-name" placeholder="New config name...">
                    <button class="btn btn-save" id="create-config-btn">Create</button>
                    <button class="btn btn-delete" id="delete-config-btn">Delete</button>
                </div>
            </div>

            <div class="card">
                <div class="card-label">R6 Sensitivity &amp; DPI</div>
                <div class="form-grid">
                    <div class="field-group">
                        <label class="field-label" for="dpi-input">Mouse DPI</label>
                        <input type="number" class="field-input" id="dpi-input" min="100" max="30000" step="50" value="1200">
                    </div>
                    <div class="field-group">
                        <label class="field-label" for="ads-mode-select">Sight / ADS Mode</label>
                        <select id="ads-mode-select">
                            <option value="standard">Standard 50 (No particular sight)</option>
                            <option value="standard_1x">Standard 50 (1.0x Holo base)</option>
                            <option value="standard_acog">Standard 50 (2.5x ACOG base)</option>
                            <option value="author">Author Zoom (60 Holo / 67 ACOG)</option>
                            <option value="custom">Custom ADS</option>
                        </select>
                    </div>
                    <div class="field-group">
                        <label class="field-label" for="sens-v-input">Vertical Sens</label>
                        <input type="number" class="field-input" id="sens-v-input" min="0.1" max="100" step="0.5" value="4">
                    </div>
                    <div class="field-group">
                        <label class="field-label" for="sens-h-input">Horizontal Sens</label>
                        <input type="number" class="field-input" id="sens-h-input" min="0.1" max="100" step="0.5" value="4">
                    </div>
                </div>
                <div class="field-group" id="custom-ads-row" style="display:none;margin-bottom:8px;">
                    <label class="field-label" for="ads-custom-input">Custom ADS Value</label>
                    <input type="number" class="field-input" id="ads-custom-input" min="1" max="200" step="1" value="50">
                </div>
                <label class="checkbox-row">
                    <input type="checkbox" id="scale-dpi-checkbox">
                    <span>Scale output by DPI (800 / DPI)</span>
                </label>
                <div class="slider-hint" style="margin-top:4px;">Leave DPI scaling OFF for standard Makcu HID (physical mouse DPI does not scale km.move).</div>
                <div class="scale-badge" id="scaling-summary">Active scale: V &times;1.270 | H &times;1.270</div>
                <button class="btn btn-save" id="save-sens-btn" style="width:100%;margin-top:10px;">Apply &amp; Save Sensitivity</button>
            </div>

            <div class="card">
                <div class="card-label">Human Randomization</div>
                <label class="checkbox-row" style="margin-top:0;margin-bottom:10px;">
                    <input type="checkbox" id="humanize-enabled-checkbox" checked>
                    <span>Enable Human Randomization</span>
                </label>
                <div class="field-group" style="margin-bottom:8px;">
                    <label class="field-label" for="humanize-strength-slider">Intensity: <span id="humanize-strength-label">35%</span></label>
                    <input type="range" min="0" max="100" step="1" value="35" id="humanize-strength-slider">
                </div>
                <div class="field-group" style="margin-bottom:8px;">
                    <label class="field-label" for="humanize-ramp-input">Start Ramp-in (ms)</label>
                    <input type="number" class="field-input" id="humanize-ramp-input" min="0" max="150" step="1" value="15">
                </div>
                <div class="slider-hint" style="margin-top:0;">Adds dt-compensated timing jitter, smooth OU vertical modulation, and zero-mean horizontal micro-tremor without long-term drift.</div>
                <button class="btn btn-save" id="save-humanize-btn" style="width:100%;margin-top:10px;">Apply &amp; Save Humanization</button>
            </div>

            <div class="card">
                <div class="card-label">Gun Config</div>
                <input type="text" id="config-search" placeholder="Search guns..." style="width:100%;margin-bottom:8px;">
                <select id="configs-dropdown"></select>
            </div>

            <div class="card">
                <div class="card-label">Save Config</div>
                <div class="save-row">
                    <input type="text" id="gun-name" placeholder="Gun name...">
                    <button class="btn btn-save" id="save-btn">Save</button>
                </div>
            </div>

            <div class="card" style="text-align:center;display:flex;gap:8px;justify-content:center;">
                <button class="btn btn-overwrite" id="overwrite-btn">Overwrite Selected</button>
                <button class="btn btn-delete" id="delete-btn">Delete Selected</button>
            </div>
            </div>
        </div>

        <script>
            document.addEventListener('DOMContentLoaded', function() {
                const slider = document.getElementById("recoil-slider");
                const sliderValue = document.getElementById("slider-value");
                const hSlider = document.getElementById("horizontal-slider");
                const hValue = document.getElementById("horizontal-value");
                const delaySlider = document.getElementById("delay-slider");
                const delayValue = document.getElementById("delay-value");
                const durationSlider = document.getElementById("duration-slider");
                const durationValue = document.getElementById("duration-value");
                const gunNameInput = document.getElementById("gun-name");
                const saveBtn = document.getElementById("save-btn");
                const deleteBtn = document.getElementById("delete-btn");
                const overwriteBtn = document.getElementById("overwrite-btn");
                const configsDropdown = document.getElementById("configs-dropdown");
                const configSearch = document.getElementById("config-search");
                const toggleBtn = document.getElementById("toggle-btn");
                const toggleButtonSelect = document.getElementById("toggle-button-select");
                const configFilesDropdown = document.getElementById("config-files-dropdown");
                const newConfigNameInput = document.getElementById("new-config-name");
                const createConfigBtn = document.getElementById("create-config-btn");
                const deleteConfigBtn = document.getElementById("delete-config-btn");
                const currentConfigBadge = document.getElementById("current-config-badge");
                const vEffectiveHint = document.getElementById("v-effective-hint");
                const hEffectiveHint = document.getElementById("h-effective-hint");
                const dpiInput = document.getElementById("dpi-input");
                const sensVInput = document.getElementById("sens-v-input");
                const sensHInput = document.getElementById("sens-h-input");
                const adsModeSelect = document.getElementById("ads-mode-select");
                const customAdsRow = document.getElementById("custom-ads-row");
                const adsCustomInput = document.getElementById("ads-custom-input");
                const scaleDpiCheckbox = document.getElementById("scale-dpi-checkbox");
                const scalingSummary = document.getElementById("scaling-summary");
                const saveSensBtn = document.getElementById("save-sens-btn");
                const humanizeEnabledCheckbox = document.getElementById("humanize-enabled-checkbox");
                const humanizeStrengthSlider = document.getElementById("humanize-strength-slider");
                const humanizeStrengthLabel = document.getElementById("humanize-strength-label");
                const humanizeRampInput = document.getElementById("humanize-ramp-input");
                const saveHumanizeBtn = document.getElementById("save-humanize-btn");

                let activeScaling = { v: 1.0, h: 1.0 };

                function updateEffectiveHints() {
                    const pd = parseFloat(sliderValue.value) || 0;
                    const hz = parseFloat(hValue.value) || 0;
                    if (Math.abs(activeScaling.v - 1.0) > 0.0001) {
                        vEffectiveHint.textContent = 'Effective output: ' + (pd * activeScaling.v).toFixed(2) + ' (\u00d7' + activeScaling.v.toFixed(3) + ')';
                    } else {
                        vEffectiveHint.textContent = '';
                    }
                    if (Math.abs(activeScaling.h - 1.0) > 0.0001) {
                        hEffectiveHint.textContent = '| Effective: ' + (hz * activeScaling.h).toFixed(2) + ' (\u00d7' + activeScaling.h.toFixed(3) + ')';
                    } else {
                        hEffectiveHint.textContent = '';
                    }
                }

                let ws;
                function connectWs() {
                    const proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
                    ws = new WebSocket(proto + '//' + location.host + '/ws');
                    ws.onopen = () => sendAll();
                    ws.onclose = () => setTimeout(connectWs, 2000);
                }
                connectWs();

                function sendAll() {
                    if (ws && ws.readyState === WebSocket.OPEN) {
                        ws.send(JSON.stringify({
                            pull_down: parseFloat(sliderValue.value) || 0,
                            horizontal: parseFloat(hValue.value) || 0,
                            horizontal_delay_ms: parseInt(delayValue.value) || 0,
                            horizontal_duration_ms: parseInt(durationValue.value) || 0
                        }));
                    }
                }

                function syncPair(sliderEl, inputEl) {
                    sliderEl.oninput = () => { inputEl.value = sliderEl.value; updateEffectiveHints(); sendAll(); };
                    inputEl.oninput = () => { sliderEl.value = inputEl.value; updateEffectiveHints(); sendAll(); };
                }
                syncPair(slider, sliderValue);
                syncPair(hSlider, hValue);
                syncPair(delaySlider, delayValue);
                syncPair(durationSlider, durationValue);
                toggleBtn.onclick = toggleStatus;
                saveBtn.onclick = saveConfig;
                deleteBtn.onclick = deleteConfig;
                overwriteBtn.onclick = overwriteConfig;
                configsDropdown.onchange = activateConfig;
                toggleButtonSelect.onchange = changeToggleButton;

                document.querySelectorAll('.tab').forEach(tab => {
                    tab.onclick = () => {
                        document.querySelectorAll('.tab').forEach(t => t.classList.remove('active'));
                        document.querySelectorAll('.tab-content').forEach(c => c.classList.remove('active'));
                        tab.classList.add('active');
                        document.getElementById('tab-' + tab.dataset.tab).classList.add('active');
                    };
                });

                function updateToggleButton(isEnabled) {
                    toggleBtn.textContent = isEnabled ? 'ON' : 'OFF';
                    toggleBtn.className = isEnabled ? 'enabled' : 'disabled';
                }

                function getStatus() {
                    fetch('/status').then(r => r.json()).then(data => {
                        updateToggleButton(data.is_enabled);
                        if (data.toggle_button) toggleButtonSelect.value = data.toggle_button;
                        if (data.current_config_file) currentConfigBadge.textContent = data.current_config_file.replace('.json', '');
                        if (data.scaling) {
                            const cfg = data.current_config_file || 'r6.json';
                            updateScalingSummary(data.scaling, cfg.toLowerCase().startsWith('r6'), cfg);
                        }
                    }).catch(() => {});
                }

                function updateScalingSummary(scaling, r6Active, configFile) {
                    activeScaling = scaling;
                    const suffix = r6Active ? (configFile || 'r6.json') : ((configFile || '') + ' - DPI only');
                    scalingSummary.textContent = 'Active scale: V \u00d7' + scaling.v.toFixed(3) + ' | H \u00d7' + scaling.h.toFixed(3) + ' (' + suffix + ')';
                    updateEffectiveHints();
                }

                function toggleCustomAdsRow() {
                    customAdsRow.style.display = adsModeSelect.value === 'custom' ? 'flex' : 'none';
                }

                function fetchSensitivity() {
                    fetch('/sensitivity').then(r => r.json()).then(data => {
                        if (data.settings) {
                            dpiInput.value = data.settings.dpi;
                            sensVInput.value = data.settings.sens_vertical;
                            sensHInput.value = data.settings.sens_horizontal;
                            adsModeSelect.value = data.settings.ads_mode;
                            adsCustomInput.value = data.settings.ads_custom;
                            scaleDpiCheckbox.checked = Boolean(data.settings.scale_by_dpi);
                            toggleCustomAdsRow();
                        }
                        if (data.scaling) {
                            updateScalingSummary(data.scaling, data.r6_active, data.current_config_file);
                        }
                    }).catch(() => {});
                }

                function saveSensitivity() {
                    const payload = {
                        dpi: parseInt(dpiInput.value, 10) || 1200,
                        sens_vertical: parseFloat(sensVInput.value) || 4.0,
                        sens_horizontal: parseFloat(sensHInput.value) || 4.0,
                        ads_mode: adsModeSelect.value || 'standard',
                        ads_custom: parseFloat(adsCustomInput.value) || 50.0,
                        scale_by_dpi: scaleDpiCheckbox.checked
                    };
                    fetch('/sensitivity', {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify(payload)
                    }).then(r => r.json()).then(data => {
                        if (data.scaling) {
                            updateScalingSummary(data.scaling, data.r6_active, data.current_config_file);
                        }
                        const msg = data.message || (typeof data.detail === 'string' ? data.detail : JSON.stringify(data.detail));
                        alert(msg);
                    }).catch(() => alert('Failed to save sensitivity settings.'));
                }

                adsModeSelect.onchange = toggleCustomAdsRow;
                saveSensBtn.onclick = saveSensitivity;

                function updateHumanizeLabel() {
                    humanizeStrengthLabel.textContent = humanizeStrengthSlider.value + '%';
                }

                function fetchHumanization() {
                    fetch('/humanization').then(r => r.json()).then(data => {
                        humanizeEnabledCheckbox.checked = Boolean(data.humanize_enabled);
                        humanizeStrengthSlider.value = Math.round((data.humanize_strength ?? 0.35) * 100);
                        humanizeRampInput.value = data.humanize_ramp_ms ?? 15;
                        updateHumanizeLabel();
                    }).catch(() => {});
                }

                function saveHumanization() {
                    const strengthPct = parseInt(humanizeStrengthSlider.value, 10);
                    const rampMs = parseInt(humanizeRampInput.value, 10);
                    const payload = {
                        humanize_enabled: humanizeEnabledCheckbox.checked,
                        humanize_strength: Number.isNaN(strengthPct) ? 0.35 : Math.max(0, Math.min(100, strengthPct)) / 100.0,
                        humanize_ramp_ms: Number.isNaN(rampMs) ? 15 : Math.max(0, Math.min(150, rampMs))
                    };
                    fetch('/humanization', {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify(payload)
                    }).then(r => r.json()).then(data => {
                        const msg = data.message || (typeof data.detail === 'string' ? data.detail : JSON.stringify(data.detail));
                        alert(msg);
                    }).catch(() => alert('Failed to save humanization settings.'));
                }

                humanizeStrengthSlider.oninput = updateHumanizeLabel;
                saveHumanizeBtn.onclick = saveHumanization;

                function changeToggleButton() {
                    fetch('/toggle-button', {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({ button: toggleButtonSelect.value })
                    }).catch(() => {});
                }

                function toggleStatus() {
                    fetch('/toggle', { method: 'POST' }).then(r => r.json()).then(data => updateToggleButton(data.is_enabled)).catch(() => {});
                }

                let allGuns = [];

                function fetchConfigs() {
                    fetch('/configs').then(r => r.json()).then(data => {
                        allGuns = Object.keys(data);
                        filterConfigs();
                    }).catch(() => {});
                }

                function filterConfigs() {
                    const q = configSearch.value.toLowerCase();
                    const prev = configsDropdown.value;
                    configsDropdown.innerHTML = '<option value="">-- Select a Gun --</option>';
                    for (const gun of allGuns) {
                        if (!q || gun.toLowerCase().includes(q)) {
                            const option = document.createElement('option');
                            option.value = gun;
                            option.textContent = gun;
                            configsDropdown.appendChild(option);
                        }
                    }
                    configsDropdown.value = prev;
                }

                function fetchConfigFiles() {
                    fetch('/config-files').then(r => r.json()).then(data => {
                        const prev = configFilesDropdown.value;
                        configFilesDropdown.innerHTML = '';
                        for (const file of data.files) {
                            const option = document.createElement('option');
                            option.value = file;
                            option.textContent = file.replace('.json', '');
                            configFilesDropdown.appendChild(option);
                        }
                        configFilesDropdown.value = data.current;
                        currentConfigBadge.textContent = data.current.replace('.json', '');
                    }).catch(() => {});
                }

                function createConfigFile() {
                    const name = newConfigNameInput.value.trim();
                    if (!name) return alert('Please enter a config name.');
                    fetch('/config-files', {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({ filename: name })
                    }).then(r => r.json()).then(data => {
                        alert(data.message || data.detail);
                        fetchConfigFiles();
                        newConfigNameInput.value = '';
                    }).catch(() => alert('Failed to create config.'));
                }

                function deleteConfigFile() {
                    const selectedFile = configFilesDropdown.value;
                    if (!selectedFile) return alert('Please select a config file to delete.');
                    if (selectedFile === 'r6.json') return alert('Cannot delete default config.');
                    if (confirm('Delete config file "' + selectedFile + '" and all its guns?')) {
                        fetch('/config-files/' + encodeURIComponent(selectedFile), { method: 'DELETE' }).then(r => r.json()).then(data => {
                            alert(data.message || data.detail);
                            fetchConfigFiles();
                        }).catch(() => alert('Failed to delete config.'));
                    }
                }

                function switchConfigFile() {
                    const selectedFile = configFilesDropdown.value;
                    if (!selectedFile) return alert('Please select a config file to load.');
                    fetch('/config-files/switch', {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({ filename: selectedFile })
                    }).then(r => r.json()).then(data => {
                        currentConfigBadge.textContent = data.current_config_file.replace('.json', '');
                        allGuns = Object.keys(data.guns);
                        filterConfigs();
                        configsDropdown.value = '';
                        fetchSensitivity();
                    }).catch(() => alert('Failed to switch config.'));
                }

                configFilesDropdown.onchange = switchConfigFile;
                createConfigBtn.onclick = createConfigFile;
                deleteConfigBtn.onclick = deleteConfigFile;

                configSearch.oninput = filterConfigs;

                function saveConfig() {
                    const gunName = gunNameInput.value.trim();
                    if (!gunName) return alert('Please enter a gun name.');
                    fetch('/configs', {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({
                            gun_name: gunName,
                            pull_down_value: parseFloat(sliderValue.value) || 0,
                            horizontal_value: parseFloat(hValue.value) || 0,
                            horizontal_delay_ms: parseInt(delayValue.value) || 0,
                            horizontal_duration_ms: parseInt(durationValue.value) || 0
                        })
                    }).then(r => r.json()).then(data => {
                        alert(data.message || data.detail);
                        fetchConfigs();
                        gunNameInput.value = '';
                    }).catch(() => alert('Failed to save config.'));
                }

                function deleteConfig() {
                    const selectedGun = configsDropdown.value;
                    if (!selectedGun) return alert('Please select a config to delete.');
                    if (confirm('Delete config for ' + selectedGun + '?')) {
                        fetch('/configs/' + encodeURIComponent(selectedGun), { method: 'DELETE' }).then(r => r.json()).then(data => {
                            alert(data.message || data.detail);
                            fetchConfigs();
                        }).catch(() => alert('Failed to delete config.'));
                    }
                }

                function overwriteConfig() {
                    const selectedGun = configsDropdown.value;
                    if (!selectedGun) return alert('Please select a config to overwrite.');
                    if (confirm('Overwrite config for ' + selectedGun + ' with current values?')) {
                        fetch('/configs', {
                            method: 'POST',
                            headers: { 'Content-Type': 'application/json' },
                            body: JSON.stringify({
                                gun_name: selectedGun,
                                pull_down_value: parseFloat(sliderValue.value) || 0,
                                horizontal_value: parseFloat(hValue.value) || 0,
                                horizontal_delay_ms: parseInt(delayValue.value) || 0,
                                horizontal_duration_ms: parseInt(durationValue.value) || 0
                            })
                        }).then(r => r.json()).then(data => {
                            alert(data.message || data.detail);
                        }).catch(() => alert('Failed to overwrite config.'));
                    }
                }

                function activateConfig() {
                    const selectedGun = configsDropdown.value;
                    if (!selectedGun) return;
                    fetch('/configs').then(r => r.json()).then(data => {
                        const cfg = data[selectedGun];
                        let pd, hz, dl, du;
                        if (typeof cfg === 'object') {
                            pd = cfg.pull_down ?? 0;
                            hz = cfg.horizontal ?? 0;
                            dl = cfg.horizontal_delay_ms ?? 500;
                            du = cfg.horizontal_duration_ms ?? 2000;
                        } else {
                            pd = cfg ?? 0;
                            hz = 0;
                            dl = 500;
                            du = 2000;
                        }
                        sliderValue.value = pd;
                        hValue.value = hz;
                        delayValue.value = dl;
                        durationValue.value = du;
                        slider.value = Math.round(pd);
                        hSlider.value = Math.round(hz);
                        delaySlider.value = dl;
                        durationSlider.value = du;
                        updateEffectiveHints();
                        sendAll();
                    }).catch(() => {});
                }

                getStatus();
                fetchConfigs();
                fetchConfigFiles();
                fetchSensitivity();
                fetchHumanization();
                setInterval(getStatus, 500);
            });
        </script>
    </body>
    </html>
    """
def get_local_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"

if __name__ == "__main__":
    local_ip = get_local_ip()
    print(f"\n  Open on this PC:      http://localhost:8000")
    print(f"  Open on another PC:   http://{local_ip}:8000\n")
    uvicorn.run(app, host="0.0.0.0", port=8000)
