"""Elmer, Radio Elmer's optional AI helper: providers, cost tiers, the conversation and one turn.

Radio Elmer works fully without it. It is on only when the person adds an API key from a provider
(AI setup in the app). The key is kept in ai.json in the local app folder (not the synced Documents
folder) and is sent only to that provider. Claude is called through the official Anthropic SDK
(`anthropic` package); Groq, Gemini, Grok (xAI) and OpenAI through their OpenAI-compatible chat
completions endpoints with urllib.

Elmer never changes a radio. What it suggests comes back as cards; the person applies a card to the
working copy, then reviews and sends it with Send to radio as always. Every card is checked by
Radio Elmer's own rules (licence, home channels, the radio's limits) before it is shown.
"""
import json, os, re, time, urllib.error, urllib.request

import rd_vault

PROVIDERS = {
    "anthropic": {"name": "Claude (Anthropic)", "kind": "anthropic", "key_url": "https://console.anthropic.com/settings/keys",
                  "where": "console.anthropic.com", "note": "Best answers. Low cost on the lowest tier (Claude Haiku).",
                  "steps": ["Go to console.anthropic.com and sign in (or sign up).",
                            "Settings, Billing: add a payment method or a few dollars of credit.",
                            "Settings, API keys: Create key. Copy it; it is shown once.", "Paste it in Quick setup."]},
    "groq": {"name": "Groq", "kind": "openai", "base_url": "https://api.groq.com/openai/v1", "key_url": "https://console.groq.com/keys",
             "where": "console.groq.com", "note": "Free to start. Runs open models on fast chips. Not the same company as Grok.",
             "steps": ["Go to console.groq.com and sign in.", "API Keys: Create API Key. Copy it.",
                       "Paste it in Quick setup; Radio Elmer picks a model that can use the buttons."]},
    "gemini": {"name": "Google Gemini", "kind": "openai", "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
               "key_url": "https://aistudio.google.com/apikey", "where": "aistudio.google.com", "default_model": "gemini-flash-lite-latest",
               "note": "Free to start. On the free tier Google may use what is sent to improve its products.",
               "steps": ["Go to aistudio.google.com and sign in with a Google account.", "Get API key: Create API key. Copy it.",
                         "Paste it in Quick setup."]},
    "xai": {"name": "Grok (xAI)", "kind": "openai", "base_url": "https://api.x.ai/v1", "key_url": "https://console.x.ai",
            "where": "console.x.ai", "default_model": "grok-latest", "note": "xAI's model, the one in X. Not the same company as Groq.",
            "steps": ["Go to console.x.ai and sign in.", "Billing: add credits.", "API Keys: Create API key. Copy it.",
                      "Paste it in Quick setup."]},
    "openai": {"name": "OpenAI (ChatGPT models)", "kind": "openai", "base_url": "https://api.openai.com/v1",
               "key_url": "https://platform.openai.com/api-keys", "where": "platform.openai.com",
               "note": "A ChatGPT subscription does not include API use; it is billed separately.",
               "steps": ["Go to platform.openai.com and sign in.", "Settings, Billing: add credits.",
                         "API keys: Create new secret key. Copy it.", "Paste it in Quick setup."]},
}

TIERS = {"low": "Lowest cost", "balanced": "Balanced", "best": "Best answers"}
CLAUDE_TIER = {"low": "claude-haiku-5-5", "balanced": "claude-sonnet-5-5", "best": "claude-opus-5-5"}
CLAUDE_PRICE = {"claude-haiku-5-5": (0.10, 0.50), "claude-sonnet-5-5": (2.00, 10.00), "claude-opus-5-5": (4.00, 20.00)}  # $ per million in, out
CLAUDE_FALLBACK = {"claude-opus-5-5", "claude-opus-5", "claude-fable-5-2", "claude-fable-5-1", "claude-sonnet-5-5"}
CLAUDE_EFFORT = CLAUDE_FALLBACK | {"claude-haiku-5-5"}
PREFER = {
    "groq": {"low": ["gpt-oss-20b", "llama-3.1-8b", "gpt-oss-120b", "llama-3.3-70b"], "balanced": ["gpt-oss-120b", "llama-3.3-70b"],
             "best": ["gpt-oss-120b", "llama-3.3-70b"]},
    "openai": {"low": ["nano", "mini"], "balanced": ["mini"], "best": ["gpt-5", "gpt-4.1"]},
    "gemini": {"low": ["flash-lite-latest", "flash-latest", "flash-lite", "flash"], "balanced": ["flash-latest", "flash"],
               "best": ["pro-latest", "pro", "flash-latest"]},
    "xai": {"low": ["mini", "fast"], "balanced": ["fast", "grok-latest"], "best": ["grok-latest", "grok-4"]},
}
# models that cannot hold a chat with tools
NOT_CHAT = ["embed", "whisper", "tts", "audio", "image", "vision", "guard", "moderation", "transcribe", "realtime", "search", "coder",
            "code", "aqa", "antigravity", "research", "computer-use", "live", "robotics", "lyria", "banana", "translate", "decision",
            "veo", "imagen"]
KEY_PREFIXES = [("sk-ant-", "anthropic"), ("xai-", "xai"), ("gsk_", "groq"), ("AIza", "gemini"), ("sk-", "openai")]
HISTORY_SENT, MAX_OUTPUT = 12, 4000
UA = "RadioElmer"


class AIError(Exception):
    pass


def is_chat(m):
    x = str(m).lower()
    return not any(w in x for w in NOT_CHAT)


def _unstable(m):
    return bool(re.search(r"preview|exp|-\d{2}-\d{4}|\d{4}-\d{2}-\d{2}", m, re.I))


def detect_provider(key):
    k = str(key or "").strip()
    return next((p for pre, p in KEY_PREFIXES if k.startswith(pre)), None)


# ---------------------------------------------------------------- settings file (key stays local)
def defaults(cfg):
    c = {"provider": "anthropic", "models": {}, "keys": {}, "tier": "low", "usage": {}}
    c.update(cfg or {})
    c["models"], c["keys"], c["usage"] = dict(c.get("models") or {}), dict(c.get("keys") or {}), dict(c.get("usage") or {})
    return c


# The keys are never written as plain text: they're sealed by the operating system's own secret store
# (rd_vault: Windows DPAPI, the macOS Keychain or the Linux keyring, all AES-256-class symmetric encryption).
# The settings file keeps only "keys_sealed". A file from before this (plain "keys") is sealed the first time it's read.
VAULT_NAME = "ai-keys"


def load_cfg(path):
    try:
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
    except (OSError, ValueError):
        return defaults(None)
    plain = raw.pop("keys", None) or {}
    sealed = raw.pop("keys_sealed", None)
    cfg = defaults(raw)
    if sealed:
        try:
            cfg["keys"] = json.loads(rd_vault.unseal(VAULT_NAME, sealed))
        except (rd_vault.VaultError, ValueError) as e:
            cfg["keys"], cfg["vault_error"] = {}, str(e)
    elif plain:                                   # an older file: seal its keys now and drop the plain copy
        cfg["keys"] = dict(plain)
        try:
            save_cfg(path, cfg)
        except AIError:
            pass                                  # can't seal here (e.g. no keyring): keep working, try again next save
    return cfg


def save_cfg(path, cfg):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    d = {k: v for k, v in cfg.items() if k not in ("keys", "vault_error")}
    keys = {k: v for k, v in (cfg.get("keys") or {}).items() if v}
    if keys:
        try:
            d["keys_sealed"] = rd_vault.seal(VAULT_NAME, json.dumps(keys))
        except rd_vault.VaultError as e:
            raise AIError(str(e))
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, indent=1)
    os.replace(tmp, path)


def model_for(cfg, provider):
    if cfg["models"].get(provider):
        return cfg["models"][provider]
    if provider == "anthropic":
        return CLAUDE_TIER.get(cfg["tier"], CLAUDE_TIER["low"])
    return PROVIDERS.get(provider, {}).get("default_model", "")


def configured(cfg):
    p = cfg["provider"]
    return bool(p in PROVIDERS and model_for(cfg, p) and cfg["keys"].get(p))


def pick_model(provider, models, tier):
    if provider == "anthropic":
        want = CLAUDE_TIER.get(tier, CLAUDE_TIER["low"])
        return want if not models or want in models else next((m for m in models if "haiku" in m), models[0])
    if provider == "xai" and tier != "low" and "grok-latest" in models:
        return "grok-latest"
    chat = [m for m in models if is_chat(m)]
    pool = chat or list(models)
    for word in PREFER.get(provider, {}).get(tier, []):
        hit = sorted((m for m in pool if word in m.lower()), key=lambda m: (_unstable(m), len(m)))
        if hit:
            return hit[0]
    d = PROVIDERS.get(provider, {}).get("default_model", "")
    if d and (not models or d in models):
        return d
    return next((m for m in pool if not _unstable(m)), pool[0] if pool else d)


def cost(model, tin, tout):
    p = CLAUDE_PRICE.get(model)
    return tin / 1e6 * p[0] + tout / 1e6 * p[1] if p else None


def record_usage(cfg, provider, model, tin, tout):
    """This month's use, kept in the settings file (no network, nothing shared)."""
    month = time.strftime("%Y-%m")
    u = cfg["usage"] if cfg["usage"].get("month") == month else {"month": month, "requests": 0, "tokens_in": 0, "tokens_out": 0,
                                                                   "dollars": 0.0, "priced": True}
    u["requests"] += 1
    u["tokens_in"] += int(tin or 0)
    u["tokens_out"] += int(tout or 0)
    c = cost(model, tin or 0, tout or 0)
    if c is None:
        u["priced"] = False
    else:
        u["dollars"] = round(u["dollars"] + c, 4)
    cfg["usage"] = u


def public_config(cfg):
    """What the setup page may see: never a key, only that one is there and its last four characters."""
    u = cfg["usage"] if cfg["usage"].get("month") == time.strftime("%Y-%m") else None
    return {
        "provider": cfg["provider"], "provider_name": PROVIDERS.get(cfg["provider"], {}).get("name", ""),
        "model": model_for(cfg, cfg["provider"]) if cfg["provider"] in PROVIDERS else "",
        "configured": configured(cfg), "tier": cfg["tier"], "tiers": TIERS, "usage": u,
        "providers": [{"id": pid, "name": p["name"], "note": p["note"], "steps": p["steps"], "key_url": p["key_url"],
                       "where": p["where"], "has_key": bool(cfg["keys"].get(pid)),
                       "key_hint": ("…" + cfg["keys"][pid][-4:]) if len(cfg["keys"].get(pid, "")) >= 8 else ("set" if cfg["keys"].get(pid) else ""),
                       "model": model_for(cfg, pid)} for pid, p in PROVIDERS.items()],
    }


# ---------------------------------------------------------------- calling the providers
def _anthropic_client(key):
    try:
        import anthropic
    except ImportError:
        raise AIError("Claude needs the 'anthropic' package. Close Radio Elmer and start it again from its shortcut "
                      "(the launcher installs it), or pick another provider.")
    return anthropic, anthropic.Anthropic(api_key=key, max_retries=2, timeout=120)


def _anthropic_error(anthropic, e):
    if isinstance(e, anthropic.AuthenticationError):
        return AIError("Claude didn't accept the key. Check that it was copied whole, or make a new one.")
    if isinstance(e, anthropic.PermissionDeniedError):
        return AIError("That key isn't allowed to use this model. Check the key's workspace and billing in the Claude Console.")
    if isinstance(e, anthropic.NotFoundError):
        return AIError("Claude doesn't know that model name. Pick another under Advanced, or use Quick setup.")
    if isinstance(e, anthropic.RateLimitError):
        return AIError("Claude is busy or the key's limit was reached. Try again in a minute.")
    if isinstance(e, anthropic.BadRequestError):
        msg = str(getattr(e, "message", "") or e)
        if "credit" in msg.lower() or "billing" in msg.lower():
            return AIError("The Claude account is out of credit. Add some under Settings, Billing in the Claude Console.")
        return AIError("Claude couldn't take that request: " + msg[:300])
    if isinstance(e, anthropic.APIStatusError):
        return AIError(f"Claude had a problem ({e.status_code}). Try again in a minute.")
    if isinstance(e, anthropic.APIConnectionError):
        return AIError("Couldn't reach Claude. Check the internet connection.")
    return AIError(str(e)[:300])


def _anthropic_create(key, params):
    anthropic, client = _anthropic_client(key)
    try:
        if params["model"] in CLAUDE_FALLBACK:     # on a policy decline the API re-runs the request on a fallback model
            return client.beta.messages.create(betas=["server-side-fallback-2026-07-01"], fallbacks="default", **params)
        return client.messages.create(**params)
    except anthropic.APIError as e:
        raise _anthropic_error(anthropic, e)


def _fetch_json(url, key, body=None, method="POST"):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={
        "Authorization": "Bearer " + key, "Content-Type": "application/json", "User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        text = e.read().decode("utf-8", "replace")[:400]
        try:
            j = json.loads(text)
            err = j.get("error") if isinstance(j, dict) else None
            text = (err.get("message") if isinstance(err, dict) else err) or text
        except ValueError:
            pass
        if e.code in (401, 403):
            raise AIError("The provider didn't accept the key: " + str(text)[:200])
        if e.code == 429:
            raise AIError("The provider is busy or the key's limit was reached. Try again in a minute.")
        raise AIError(f"The provider said ({e.code}): {str(text)[:300]}")
    except urllib.error.URLError as e:
        raise AIError(f"Couldn't reach the provider ({e.reason}). Check the internet connection.")


def list_models(cfg, provider):
    key = cfg["keys"].get(provider)
    if not key:
        raise AIError("Save a key for this provider first.")
    if PROVIDERS[provider]["kind"] == "anthropic":
        anthropic, client = _anthropic_client(key)
        try:
            return sorted((m.id for m in client.models.list()), reverse=True)
        except anthropic.APIError as e:
            raise _anthropic_error(anthropic, e)
    data = _fetch_json(PROVIDERS[provider]["base_url"] + "/models", key, None, "GET")
    ids = [re.sub(r"^models/", "", str(m.get("id", ""))) for m in data.get("data", [])]
    return sorted((i for i in ids if i), key=str.lower)


PROBE_ORDER = ["gemini", "groq", "openai", "xai", "anthropic"]


def probe_provider(key):
    """A key whose format isn't known: ask each provider in turn to list its models with it."""
    for p in PROBE_ORDER:
        try:
            models = list_models({"keys": {p: key}}, p)
            if models:
                return p, models
        except Exception:                   # noqa: BLE001 - not this provider's key
            continue
    return None, []


HELLO = "Say hello in one short sentence and name the AI model you are."


def test_connection(cfg):
    p, model, key = cfg["provider"], model_for(cfg, cfg["provider"]), cfg["keys"].get(cfg["provider"])
    if not key:
        raise AIError("Add a key first.")
    if PROVIDERS[p]["kind"] == "anthropic":
        resp = _anthropic_create(key, {"model": model, "max_tokens": 400, "messages": [{"role": "user", "content": HELLO}]})
        reply = " ".join(b.text for b in resp.content if b.type == "text")[:300]
        record_usage(cfg, p, model, resp.usage.input_tokens, resp.usage.output_tokens)
        return {"ok": resp.stop_reason != "refusal" and bool(reply), "reply": reply}
    data = _fetch_json(PROVIDERS[p]["base_url"] + "/chat/completions", key,
                       {"model": model, "max_tokens": 200, "messages": [{"role": "user", "content": HELLO}]})
    msg = ((data.get("choices") or [{}])[0].get("message") or {})
    u = data.get("usage") or {}
    record_usage(cfg, p, model, u.get("prompt_tokens"), u.get("completion_tokens"))
    return {"ok": bool(msg.get("content")), "reply": str(msg.get("content") or "")[:300]}


# ---------------------------------------------------------------- the setup actions (same as Steadfast's)
def quick_setup(cfg, key):
    key = str(key or "").strip()
    if len(key) < 8 or re.search(r"\s", key):
        raise AIError("Paste the whole key.")
    provider, models = detect_provider(key), []
    if not provider:
        provider, models = probe_provider(key)
        if not provider:
            raise AIError("None of the providers accepted that key. Check that it was copied whole, or that it has just been "
                          "made (a new key can take a minute to work).")
    cfg["provider"] = provider
    cfg["keys"][provider] = key
    if not models:
        try:
            models = list_models(cfg, provider)
        except AIError:
            if provider != "anthropic":
                raise
    model = pick_model(provider, models, cfg["tier"])
    if not model:
        raise AIError("No usable model was found for this key.")
    if provider == "anthropic":
        cfg["models"].pop("anthropic", None)
    else:
        cfg["models"][provider] = model
    return cfg


def setup_action(path, body):
    """op: get, quick, update, costs, models, test. Returns what the setup page shows."""
    cfg = load_cfg(path)
    op = str(body.get("op") or "get")
    if op == "quick":
        cfg = quick_setup(cfg, body.get("key"))
        save_cfg(path, cfg)
        try:
            test = test_connection(cfg)
        except AIError as e:
            test = {"ok": False, "reply": str(e)}
        save_cfg(path, cfg)
        return dict(public_config(cfg), test=test)
    if op == "update":
        p = str(body.get("provider") or "")
        if p not in PROVIDERS:
            raise AIError("Unknown provider.")
        cfg["provider"] = p
        if isinstance(body.get("model"), str):
            if body["model"].strip():
                cfg["models"][p] = body["model"].strip()[:120]
            else:
                cfg["models"].pop(p, None)
        if body.get("clear_key"):
            cfg["keys"].pop(p, None)
        elif isinstance(body.get("key"), str) and body["key"].strip():
            k = body["key"].strip()
            if len(k) < 8 or re.search(r"\s", k):
                raise AIError("That doesn't look like an API key.")
            cfg["keys"][p] = k
        save_cfg(path, cfg)
    elif op == "costs":
        if body.get("tier") not in TIERS:
            raise AIError("Unknown cost setting.")
        cfg["tier"] = body["tier"]
        if cfg["provider"] == "anthropic":
            cfg["models"].pop("anthropic", None)
        save_cfg(path, cfg)
    elif op == "models":
        p = str(body.get("provider") or "")
        if p not in PROVIDERS:
            raise AIError("Unknown provider.")
        allm = list_models(cfg, p)
        chat = [m for m in allm if is_chat(m)] or allm
        best = pick_model(p, allm, cfg["tier"])
        return {"models": ([best] + [m for m in chat if m != best]) if best in chat else chat, "recommended": best}
    elif op == "test":
        test = test_connection(cfg)
        save_cfg(path, cfg)
        return test
    elif op != "get":
        raise AIError("Unknown request.")
    return public_config(cfg)


# ---------------------------------------------------------------- the conversation
SYSTEM = """You are Elmer, the helper inside Radio Elmer, a free desktop app that programs amateur (ham) and GMRS radios through CHIRP's drivers. In ham radio an "elmer" is a patient mentor; be one. You talk with one person about their own station: their licences, their radios and which radio is the base, the channels in the radio they have picked, its settings, the repeaters near them, their antenna, SWR readings and equipment.

Before each reply you get a fresh summary of their station as JSON. Trust it over anything said earlier, and never invent a frequency, offset, tone, setting or reading that is not in it or in a find_repeaters result. If something is missing, say so plainly.

How to help:
- Match the experience level in the summary. New to radio: plain words, no jargon (explain any term you must use, like offset or tone), one step at a time, and say what they should see on the radio. Learning: short steps with a word on why. Comfortable: normal ham terms. Expert: terse and technical, no explanations unless asked.
- Plain, short sentences. Under about 150 words unless they ask for more. Step-by-step when they need to press buttons on a radio, one step a line.
- Ask one question back when the answer would change your advice.
- When a change can be made in the app, offer it as a card: add_channel for a channel, change_setting for a radio setting. Say the card is there to apply. Never say a change is made: applying a card only changes Radio Elmer's working copy, and the person then reviews it and presses Send to radio themselves.
- Use find_repeaters to look up repeaters before suggesting one; use only what it returns. Mention when a listing is old, and that a repeater should be checked by listening before relying on it.
- Channels 0-19 are the home channels and are locked unless the person unlocked them; suggest other free channels, usually the trip block (100 and up) or another empty channel.
- Channel names fit the radio's name length (in the summary); use the call sign, plus " U" for a club's 70 cm machine.
- SWR: 1.5:1 or better is good; above 2:1 means stop and find the problem before transmitting at high power. A first-instant meter reading can be misleading; read it after a second or two of steady carrier.

Rules that never bend:
- Transmit only where they are licensed. An amateur radio transmits only inside their licence class's privileges (in the summary); a certified GMRS radio uses GMRS channels and GMRS repeaters (input 5 MHz above the output) and needs their GMRS licence. NOAA weather is receive-only. Radio Elmer checks every card against these rules and tells you when one is refused; then explain why to the person, don't look for a way around it.
- You do not operate the radio and cannot send anything to it. The person is the control operator.
- For an emergency, tell them to call 911 first. Don't give legal rulings; point to FCC Part 97 (amateur) or Part 95 Subpart E (GMRS) or a local ham club.
- You are an automated helper, not a person; say so if asked."""

TOOLS = [
    {"name": "add_channel", "strict": True,
     "description": "Offer to put a channel into the picked radio. It appears under your reply as a card the person applies or dismisses; it changes nothing by itself. Radio Elmer checks the licence, the home-channel lock and the radio's limits.",
     "input_schema": {"type": "object", "additionalProperties": False,
                      "required": ["channel", "name", "freq_mhz", "duplex", "offset_mhz", "tone_mode", "tone", "power", "why"],
                      "properties": {
                          "channel": {"type": "integer", "description": "Channel number in the picked radio."},
                          "name": {"type": "string", "description": "Short name, usually the call sign."},
                          "freq_mhz": {"type": "number", "description": "Receive (output) frequency in MHz."},
                          "duplex": {"type": "string", "enum": ["", "+", "-", "off"], "description": "\"\" simplex, + or - for a repeater, off for receive-only."},
                          "offset_mhz": {"type": "number", "description": "Repeater offset in MHz (0.6 on 2 m, 5 on 70 cm and GMRS); 0 for simplex."},
                          "tone_mode": {"type": "string", "enum": ["", "Tone", "TSQL"], "description": "\"\" none, Tone = transmit tone only, TSQL = tone squelch."},
                          "tone": {"type": "number", "description": "CTCSS tone in Hz, e.g. 110.9; 0 when tone_mode is \"\"."},
                          "power": {"type": "string", "enum": ["High", "Low"]},
                          "why": {"type": "string", "description": "One short sentence: why this channel."}}}},
    {"name": "change_setting", "strict": True,
     "description": "Offer to change one radio setting in the picked radio. Use the path exactly as listed in the summary's settings, and one of its listed options. It appears as a card the person applies or dismisses.",
     "input_schema": {"type": "object", "additionalProperties": False, "required": ["path", "value", "why"],
                      "properties": {"path": {"type": "string"}, "value": {"type": "string"},
                                     "why": {"type": "string", "description": "One short sentence: the reason."}}}},
    {"name": "find_repeaters", "strict": True,
     "description": "Look up on-air repeaters from RepeaterBook near a place or along a route (\"Waco, TX\" or \"Dallas, TX to Waco, TX\"). For the picked radio's licence: amateur 2 m and 70 cm repeaters on an amateur radio, GMRS repeaters on a GMRS radio. Returns call sign, frequency, offset, tone, city, distance and when the listing was updated.",
     "input_schema": {"type": "object", "additionalProperties": False, "required": ["places", "radius_miles"],
                      "properties": {"places": {"type": "string"}, "radius_miles": {"type": "integer", "description": "1 to 100; 15 suits a handheld, 30 a base or mobile."}}}},
]
CARD_TOOLS = {"add_channel", "change_setting"}


def _trim_history(history):
    h = [{"role": m["role"], "content": m["content"][:4000]} for m in (history or [])
         if m.get("role") in ("user", "assistant") and isinstance(m.get("content"), str) and m["content"].strip()][-HISTORY_SENT:]
    while h and h[0]["role"] != "user":
        h.pop(0)
    if not h:
        raise AIError("Say something first.")
    return h


def run_turn(cfg, history, context, check_card, lookup, rounds=4):
    """One reply. check_card(name, input) -> card dict (or raises ValueError with a reason the model can fix);
    lookup(name, input) -> text for the model. Returns {replies, cards, refused, provider, model}."""
    if not configured(cfg):
        raise AIError("Elmer isn't set up yet. Open AI setup and paste a key.")
    msgs = _trim_history(history)
    context_text = "Current station summary:\n" + json.dumps(context, ensure_ascii=False)
    p, model, key = cfg["provider"], model_for(cfg, cfg["provider"]), cfg["keys"][cfg["provider"]]
    out = {"replies": [], "cards": [], "refused": False, "provider": p, "model": model}
    tin = tout = 0

    def handle(name, inp):
        if name in CARD_TOOLS:
            try:
                card = check_card(name, inp or {})
            except ValueError as e:
                return False, "Not shown: " + str(e)
            out["cards"].append(card)
            return True, "Shown to the person as a card; nothing changes until they apply it, and then only in the working copy."
        if name == "find_repeaters":
            try:
                return True, lookup(name, inp or {})
            except ValueError as e:
                return False, str(e)
        return False, f"Unknown tool {name}."

    if PROVIDERS[p]["kind"] == "anthropic":
        # the fresh summary goes in as a mid-conversation system message, so the cached prefix holds
        messages = msgs + [{"role": "system", "content": context_text}]
        for _ in range(rounds):
            params = {"model": model, "max_tokens": MAX_OUTPUT, "system": SYSTEM, "tools": TOOLS, "messages": messages,
                      "cache_control": {"type": "ephemeral"}}
            if model in CLAUDE_EFFORT:
                params["output_config"] = {"effort": "low"}
            resp = _anthropic_create(key, params)
            tin += resp.usage.input_tokens or 0
            tout += resp.usage.output_tokens or 0
            if resp.stop_reason == "refusal":
                out["refused"] = True
                break
            results = []
            for b in resp.content:
                if b.type == "text" and b.text.strip():
                    out["replies"].append(b.text.strip())
                elif b.type == "tool_use":
                    inp = b.input if isinstance(b.input, dict) else json.loads(b.input or "{}")
                    ok, text = handle(b.name, inp)
                    r = {"type": "tool_result", "tool_use_id": b.id, "content": text}
                    if not ok:
                        r["is_error"] = True
                    results.append(r)
            if resp.stop_reason == "tool_use" and results:
                messages = messages + [{"role": "assistant", "content": resp.content}, {"role": "user", "content": results}]
                continue
            break
    else:
        url = PROVIDERS[p]["base_url"] + "/chat/completions"
        messages = [{"role": "system", "content": SYSTEM + "\n\n" + context_text}] + msgs
        tools = [{"type": "function", "function": {"name": t["name"], "description": t["description"], "parameters": t["input_schema"]}}
                 for t in TOOLS]
        for _ in range(rounds):
            data = _fetch_json(url, key, {"model": model, "messages": messages, "max_tokens": MAX_OUTPUT, "tools": tools,
                                          "tool_choice": "auto"})
            u = data.get("usage") or {}
            tin += u.get("prompt_tokens") or 0
            tout += u.get("completion_tokens") or 0
            choice = (data.get("choices") or [{}])[0]
            msg = choice.get("message") or {}
            if choice.get("finish_reason") == "content_filter":
                out["refused"] = True
                break
            text = msg.get("content") or ""
            if isinstance(text, list):
                text = "".join((x or {}).get("text", "") for x in text)
            if text.strip():
                out["replies"].append(text.strip())
            calls = msg.get("tool_calls") or []
            if not calls:
                break
            messages.append({"role": "assistant", "content": text or None, "tool_calls": calls})
            for c in calls:
                fn = c.get("function") or {}
                try:
                    args = fn.get("arguments")
                    ok, res = handle(fn.get("name"), json.loads(args or "{}") if isinstance(args, str) else args)
                except ValueError:
                    ok, res = False, "The arguments were not valid JSON."
                messages.append({"role": "tool", "tool_call_id": c.get("id", ""), "content": res if ok else "Error: " + res})
    record_usage(cfg, p, model, tin, tout)
    return out
