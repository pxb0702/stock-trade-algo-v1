"""
WeChat Notification Module
Supports:
1. Server酱 (ServerChan Turbo): https://sctapi.ftqq.com/{sendkey}.send
2. PushPlus: https://www.pushplus.plus/send
3. WeCom Group Bot Webhook (optional): https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=...

All notification attempts and messages are persisted locally in data/notification_logs.json.
"""

import os
import json
import urllib.request
import urllib.parse
from datetime import datetime
from typing import Dict, Any, List, Optional

DATA_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data")
CONFIG_FILE = os.path.join(DATA_DIR, "paper_config.json")
LOG_FILE = os.path.join(DATA_DIR, "notification_logs.json")

DEFAULT_WECHAT_CONFIG = {
    "provider": "serverchan",  # "serverchan" | "pushplus" | "wecom"
    "serverchan_key": "",
    "pushplus_token": "",
    "wecom_webhook": "",
    "enabled": True,
}


def load_wechat_config() -> Dict[str, Any]:
    """Load WeChat notification configuration from disk."""
    os.makedirs(DATA_DIR, exist_ok=True)
    cfg = dict(DEFAULT_WECHAT_CONFIG)
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                saved = json.load(f)
                if isinstance(saved, dict):
                    cfg.update(saved)
        except Exception as e:
            print(f"[Notifier] Error reading {CONFIG_FILE}: {e}")
    return cfg


def save_wechat_config(updates: Dict[str, Any]) -> Dict[str, Any]:
    """Persist WeChat notification configuration to disk."""
    cfg = load_wechat_config()
    for k in ("provider", "serverchan_key", "pushplus_token", "wecom_webhook", "enabled"):
        if k in updates:
            val = updates[k]
            cfg[k] = val.strip() if isinstance(val, str) else val
    os.makedirs(DATA_DIR, exist_ok=True)
    with open(CONFIG_FILE, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    return cfg


def load_notification_logs(limit: int = 50) -> List[Dict[str, Any]]:
    """Load recent notification history."""
    if not os.path.exists(LOG_FILE):
        return []
    try:
        with open(LOG_FILE, "r", encoding="utf-8") as f:
            logs = json.load(f)
            if isinstance(logs, list):
                return logs[:limit]
    except Exception:
        pass
    return []


def _append_log(entry: Dict[str, Any]) -> None:
    os.makedirs(DATA_DIR, exist_ok=True)
    logs = load_notification_logs(limit=200)
    logs.insert(0, entry)
    logs = logs[:200]
    try:
        with open(LOG_FILE, "w", encoding="utf-8") as f:
            json.dump(logs, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"[Notifier] Error saving notification log: {e}")


def _post_json(url: str, payload: Dict[str, Any], timeout: float = 8.0) -> Dict[str, Any]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json; charset=utf-8", "User-Agent": "StockTradeAlgo/2.2"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="ignore"))


def _post_form(url: str, payload: Dict[str, str], timeout: float = 8.0) -> Dict[str, Any]:
    data = urllib.parse.urlencode(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/x-www-form-urlencoded; charset=utf-8", "User-Agent": "StockTradeAlgo/2.2"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="ignore"))


MESSAGE_PREFIX = "[日线波段]"


def send_wechat_message(title: str, markdown_content: str, event_type: str = "SIGNAL") -> Dict[str, Any]:
    """
    Send a Markdown notification to WeChat via the configured provider.
    Automatically prepends the [日线波段] prefix to distinguish from other agents.
    If no SendKey/Token is configured yet, records the message locally as 'pending_key'.
    """
    cfg = load_wechat_config()
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    provider = cfg.get("provider", "serverchan")

    clean_title = (title or "").strip()
    if not clean_title.startswith(MESSAGE_PREFIX):
        title = f"{MESSAGE_PREFIX} {clean_title}"

    clean_body = (markdown_content or "").strip()
    if not clean_body.startswith((MESSAGE_PREFIX, f"**{MESSAGE_PREFIX}**")):
        markdown_content = f"**{MESSAGE_PREFIX}**\n\n{clean_body}"

    if not cfg.get("enabled", True):
        res = {
            "timestamp": now_str,
            "event_type": event_type,
            "provider": provider,
            "title": title,
            "content": markdown_content,
            "status": "disabled",
            "detail": "微信推送开关已关闭，仅本地记录",
        }
        _append_log(res)
        return res

    status = "pending_key"
    detail = "尚未填写微信 SendKey / Token，已记录至本地通知历史"

    try:
        if provider == "serverchan":
            key = (cfg.get("serverchan_key") or "").strip()
            if key:
                url = f"https://sctapi.ftqq.com/{key}.send"
                resp = _post_form(url, {"title": title[:32], "desp": markdown_content})
                if resp.get("code") == 0:
                    status = "sent"
                    detail = "Server酱推送成功"
                else:
                    status = "failed"
                    detail = f"Server酱返回异常: {resp.get('message', resp)}"
        elif provider == "pushplus":
            token = (cfg.get("pushplus_token") or "").strip()
            if token:
                resp = _post_json(
                    "https://www.pushplus.plus/send",
                    {
                        "token": token,
                        "title": title,
                        "content": markdown_content,
                        "template": "markdown",
                    },
                )
                if resp.get("code") == 200:
                    status = "sent"
                    detail = "PushPlus 推送成功"
                else:
                    status = "failed"
                    detail = f"PushPlus 返回异常: {resp.get('msg', resp)}"
        elif provider == "wecom":
            webhook = (cfg.get("wecom_webhook") or "").strip()
            if webhook:
                resp = _post_json(
                    webhook,
                    {
                        "msgtype": "markdown",
                        "markdown": {"content": f"### {title}\n{markdown_content}"},
                    },
                )
                if resp.get("errcode") == 0:
                    status = "sent"
                    detail = "企业微信机器人推送成功"
                else:
                    status = "failed"
                    detail = f"企业微信返回异常: {resp.get('errmsg', resp)}"
    except Exception as e:
        status = "failed"
        detail = f"网络请求失败: {e}"

    entry = {
        "timestamp": now_str,
        "event_type": event_type,
        "provider": provider,
        "title": title,
        "content": markdown_content,
        "status": status,
        "detail": detail,
    }
    _append_log(entry)
    return entry
