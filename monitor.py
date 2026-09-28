#!/usr/bin/env python3
"""
ransomware.live 한국(KR) 신규 피해자 모니터링 -> Discord 웹훅 알림

GitHub Actions 에서 1시간마다 실행되는 것을 전제로 작성되었습니다.
중복 알림 방지를 위한 상태 파일은 저장소에 커밋되어 유지됩니다.

필요 환경변수 (GitHub Secrets):
  RANSOMWARE_API_KEY   ransomware.live API PRO 키
  DISCORD_WEBHOOK_URL  Discord 채널 웹훅 URL

선택 환경변수:
  TARGET_COUNTRY       기본값 KR (콤마로 복수 지정 가능, 예: "KR,JP")
  STATE_FILE           기본값 state.json
"""

import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

API_URL = "https://api-pro.ransomware.live/victims/recent"
TIMEOUT = 30
# 최초 실행 시 과거 항목이 한꺼번에 쏟아지는 것을 막기 위한 값
FIRST_RUN_NOTIFY_LIMIT = 3
# Discord 는 한 메시지에 embed 10개까지 허용
EMBEDS_PER_MESSAGE = 10
DISCORD_COLOR = 0xD93025


def env(name, default=None, required=False):
    value = os.environ.get(name, default)
    if required and not value:
        sys.exit(f"[!] 환경변수 {name} 가 설정되지 않았습니다.")
    return value


def fetch_recent_victims(api_key):
    req = urllib.request.Request(
        API_URL,
        headers={"X-API-KEY": api_key, "accept": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        payload = json.load(resp)
    return payload.get("victims", [])


def load_state(path):
    try:
        with open(path, "r", encoding="utf-8") as fp:
            data = json.load(fp)
    except FileNotFoundError:
        return None                     # 최초 실행 구분용
    except (json.JSONDecodeError, OSError):
        return {"seen": []}

    if isinstance(data, list):          # 구버전 포맷 호환
        return {"seen": data}
    return data


def save_state(path, seen):
    payload = {
        # 날짜 단위로만 갱신되므로 하루에 한 번만 커밋이 발생합니다.
        # 이 커밋이 저장소 활동으로 인정되어 스케줄 워크플로 자동 비활성화도 방지합니다.
        "last_run_date": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "seen": sorted(seen),
    }
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as fp:
        json.dump(payload, fp, indent=1, ensure_ascii=False)
        fp.write("\n")
    os.replace(tmp, path)


def truncate(text, limit):
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    return text[: limit - 3] + "..."


def build_embed(v):
    fields = [
        {"name": "공격그룹", "value": v.get("group") or "-", "inline": True},
        {"name": "국가", "value": v.get("country") or "-", "inline": True},
        {"name": "분야", "value": v.get("activity") or "-", "inline": True},
    ]

    if v.get("website"):
        fields.append(
            {"name": "사이트", "value": truncate(v["website"], 200), "inline": True}
        )
    if v.get("data_size"):
        fields.append(
            {"name": "유출량", "value": str(v["data_size"]), "inline": True}
        )
    if v.get("attackdate"):
        fields.append(
            {"name": "공격일", "value": v["attackdate"][:19], "inline": True}
        )

    embed = {
        "title": truncate(v.get("victim") or "(이름 없음)", 250),
        "color": DISCORD_COLOR,
        "description": truncate(v.get("description"), 1000) or None,
        "fields": fields,
        "footer": {"text": "ransomware.live"},
    }

    if v.get("permalink"):
        embed["url"] = v["permalink"]
    if v.get("discovered"):
        embed["timestamp"] = v["discovered"]

    return {k: val for k, val in embed.items() if val is not None}


def post_discord(webhook_url, payload, retries=3):
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        webhook_url,
        data=data,
        headers={
            "Content-Type": "application/json",
            # Cloudflare 가 urllib 기본 User-Agent 를 403 으로 차단하므로 필수입니다
            "User-Agent": "ransomware-kr-monitor/1.0 (+https://github.com)",
        },
    )

    for attempt in range(retries):
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
                if resp.status in (200, 204):
                    return True
        except urllib.error.HTTPError as exc:
            # 429 (rate limit) 는 잠시 후 재시도
            if exc.code == 429 and attempt < retries - 1:
                time.sleep(5)
                continue
            raise
        except urllib.error.URLError:
            if attempt < retries - 1:
                time.sleep(5)
                continue
            raise
    return False


def notify(webhook_url, victims):
    for i in range(0, len(victims), EMBEDS_PER_MESSAGE):
        chunk = victims[i : i + EMBEDS_PER_MESSAGE]
        payload = {
            "content": f"🚨 **한국 관련 신규 랜섬웨어 피해자 {len(chunk)}건**",
            "embeds": [build_embed(v) for v in chunk],
        }
        post_discord(webhook_url, payload)
        time.sleep(1)     # 연속 전송 시 rate limit 완화


def main():
    api_key = env("RANSOMWARE_API_KEY", required=True)
    webhook_url = env("DISCORD_WEBHOOK_URL", required=True)

    targets = {
        c.strip().upper()
        for c in env("TARGET_COUNTRY", "KR").split(",")
        if c.strip()
    }
    state_file = env("STATE_FILE", "state.json")

    try:
        victims = fetch_recent_victims(api_key)
    except Exception as exc:                      # noqa: BLE001
        sys.exit(f"[!] API 호출 실패: {exc}")

    state = load_state(state_file)
    first_run = state is None
    seen = set(state.get("seen", [])) if state else set()

    matched = [
        v for v in victims if (v.get("country") or "").upper() in targets
    ]
    fresh = [v for v in matched if v.get("id") and v["id"] not in seen]

    # 최초 실행이면 과거 항목 폭주를 막고 최신 몇 건만 통지
    to_notify = fresh[:FIRST_RUN_NOTIFY_LIMIT] if first_run else fresh

    if to_notify:
        try:
            notify(webhook_url, to_notify)
        except Exception as exc:                  # noqa: BLE001
            # 상태를 저장하지 않고 종료하여 다음 실행에서 재시도되도록 합니다.
            sys.exit(f"[!] Discord 전송 실패: {exc}")

    seen.update(v["id"] for v in matched if v.get("id"))
    save_state(state_file, seen)

    print(
        f"[+] 조회 {len(victims)}건 / 대상국가 {len(matched)}건 / "
        f"신규 {len(fresh)}건 / 알림 {len(to_notify)}건"
    )


if __name__ == "__main__":
    main()
