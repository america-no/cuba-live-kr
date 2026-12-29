"""LLM 번역: 무료 등급 공급자를 품질 순서대로 시도한다.

공급자 종류
  gemini  Google AI Studio API (GEMINI_API_KEY).
          model 에 "auto:pro" / "auto:flash" / "auto:flash-lite" 를 주면 실행 시점에
          ListModels 로 해당 계열의 최신 정식 모델을 골라 쓴다(모델 세대가 바뀌어도 설정 수정 불필요).
  openai  OpenAI 호환 Chat Completions (OpenRouter, Groq 등). base_url, key_env 지정.
          model 에 "auto" 를 주면 {base_url}/models 목록에서 prefer 순서로 고른다
          (require_suffix 로 ':free' 모델만 고르게 할 수 있음).

비율 제한 대응 (fallback)
  - 공급자 순서 = 품질 순서. 성공할 때마다 남은 항목은 다시 맨 위(최고 품질) 공급자부터 시도.
  - 분당 한도(429, 재시도 대기 ≤ 60초): 그만큼 기다렸다가 1회 재시도.
  - 일일 한도(429 PerDay·quota 0): 재설정 시각(태평양 자정 또는 서버가 알려준 시각)까지 '차단'으로
    기록 → state.json 에 저장되어 다음 실행들도 호출하지 않고 바로 다음 공급자로 넘어간다.
  - 키가 없는 공급자는 조용히 건너뛴다(선택 공급자를 설정에 두어도 무방).
  - 5xx 는 10초 뒤 1회 재시도, 같은 실행에서 2번 실패한 공급자는 그 실행 동안 제외.
  - 품질 검증에서 떨어진 항목은 다음 공급자에게 넘긴다.
  - 모든 공급자가 막히면 항목은 대기열에 남고 다음 실행에서 다시 시도한다(게시 지연, 품질 유지).
"""
from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

from sources import Entry

KST = timezone(timedelta(hours=9))

HERE = Path(__file__).parent
TAGS = ["속보", "쿠바정부", "미국정부", "미국정치", "국제반응", "현장", "분석", "경제", "항공/물류", "시민사회"]

ITEM_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "items": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "id": {"type": "STRING"},
                    "title_src": {"type": "STRING"},
                    "title_ko": {"type": "STRING"},
                    "body_ko": {"type": "STRING"},
                    "tag": {"type": "STRING", "enum": TAGS},
                    "x_post": {"type": "STRING", "nullable": True},
                },
                "required": ["id", "title_src", "title_ko", "body_ko", "tag"],
            },
        }
    },
    "required": ["items"],
}


class ProviderError(Exception):
    """공급자 호출 실패.

    until      이 시각까지 이 공급자를 쓰지 말 것(일일 한도 등) — 실행 간에 유지된다
    retry_after 이 초만큼 기다리면 다시 시도해 볼 만함(분당 한도)
    skip       이번 실행에서 이 공급자는 쓸 수 없음(키 없음, 모델 없음)
    transient  잠깐 뒤 재시도할 만한 서버 오류(5xx)
    """

    def __init__(self, msg, *, until=None, retry_after=None, skip=False, transient=False):
        super().__init__(msg)
        self.until, self.retry_after, self.skip, self.transient = until, retry_after, skip, transient


class ModelUnavailable(ProviderError):
    pass


PACIFIC = ZoneInfo("America/Los_Angeles")


def _next_pacific_midnight(now: datetime) -> datetime:
    """Gemini 일일 한도 재설정 시각(태평양 자정)."""
    local = now.astimezone(PACIFIC)
    nxt = (local + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return nxt.astimezone(timezone.utc)


def _parse_seconds(v) -> float | None:
    try:
        return float(str(v).rstrip("s"))
    except (TypeError, ValueError):
        return None


def _gemini_429(r: requests.Response) -> ProviderError:
    """Gemini 429 응답 해석: 일일 한도면 until, 분당 한도면 retry_after."""
    now = datetime.now(timezone.utc)
    text = r.text
    retry, daily = None, False
    try:
        for d in r.json().get("error", {}).get("details", []):
            if d.get("@type", "").endswith("RetryInfo"):
                retry = _parse_seconds(d.get("retryDelay"))
            for v in d.get("violations", []) or []:
                qid = (v.get("quotaId") or "") + (v.get("quotaMetric") or "")
                if "PerDay" in qid or "per_day" in qid.lower():
                    daily = True
    except ValueError:
        pass
    if "limit: 0" in text or "check your plan and billing" in text:
        daily = True  # 무료 등급이 없는 모델(한도 0) — 하루 한 번만 다시 확인
    if daily:
        until = _next_pacific_midnight(now)
        if retry and now + timedelta(seconds=retry) > until:
            until = now + timedelta(seconds=retry)
        return ProviderError(f"HTTP 429 일일 한도 소진: {text[:160]}", until=until)
    if retry is not None and retry > 120:
        return ProviderError(f"HTTP 429: {text[:160]}", until=now + timedelta(seconds=retry))
    return ProviderError(f"HTTP 429 분당 한도: {text[:160]}", retry_after=retry if retry is not None else 30)


def _openai_429(r: requests.Response) -> ProviderError:
    """OpenAI 호환 429: retry-after(초) 또는 x-ratelimit-reset(OpenRouter: ms epoch) 헤더 해석."""
    now = datetime.now(timezone.utc)
    wait = _parse_seconds(r.headers.get("retry-after"))
    reset = r.headers.get("x-ratelimit-reset") or r.headers.get("x-ratelimit-reset-requests")
    if wait is None and reset:
        v = _parse_seconds(reset)
        if v is not None:
            wait = max(0.0, v / 1000 - now.timestamp()) if v > 1e11 else v
    text = r.text[:160]
    if wait is None:
        wait = 3600 if "per-day" in text.lower() or "daily" in text.lower() else 30
    if wait > 120:
        return ProviderError(f"HTTP 429 한도 소진: {text}", until=now + timedelta(seconds=wait))
    return ProviderError(f"HTTP 429 분당 한도: {text}", retry_after=wait)


def _http_error(r: requests.Response, kind: str) -> ProviderError:
    if r.status_code == 429:
        return _gemini_429(r) if kind == "gemini" else _openai_429(r)
    return ProviderError(f"HTTP {r.status_code}: {r.text[:300]}", transient=r.status_code >= 500)


# ------------------------------------------------------------------ Gemini
GEMINI_BASE = "https://generativelanguage.googleapis.com/v1beta"
_gemini_models: list[str] | None = None
_dead_models: set[str] = set()  # 이번 실행에서 404(사용 불가)가 난 모델
_no_thinking: set[str] = set()  # thinkingConfig 를 거부한 모델


def gemini_candidates(model: str, key: str) -> list[str]:
    """'auto:<계열>' -> 해당 계열 후보 모델 id 목록(버전 높은 순, 같은 버전이면 정식 우선, 마지막에 -latest 별칭).

    ListModels 에는 신규 사용자가 쓸 수 없는 옛 모델도 남아 있으므로, 호출자가 앞에서부터 시도하며
    404 가 나면 다음 후보로 넘어간다.
    """
    global _gemini_models
    if not model.startswith("auto:"):
        return [model]
    tier = model[5:]
    if _gemini_models is None:
        r = requests.get(f"{GEMINI_BASE}/models", params={"pageSize": 1000},
                         headers={"x-goog-api-key": key}, timeout=30)
        if r.status_code != 200:
            raise _http_error(r, "gemini")
        _gemini_models = [m["name"].removeprefix("models/") for m in r.json().get("models", [])
                          if "generateContent" in m.get("supportedGenerationMethods", [])]
    cands = []
    for name in _gemini_models:
        m = re.fullmatch(rf"gemini-(\d+(?:\.\d+)?)-{re.escape(tier)}(-preview(?:-[\w-]+)?)?", name)
        if m:
            cands.append((float(m.group(1)), m.group(2) is None, name))
    out = [name for *_, name in sorted(cands, reverse=True)]
    alias = f"gemini-{tier}-latest"
    if alias in _gemini_models:
        out.append(alias)
    out = [m for m in out if m not in _dead_models]
    if not out:
        raise ProviderError(f"'{tier}' 계열에 사용 가능한 모델 없음", skip=True)
    return out[:5]


def _call_gemini(p: dict, system: str, user: str) -> str:
    key = os.environ.get(p.get("key_env", "GEMINI_API_KEY"), "")
    if not key:
        raise ProviderError("API 키 없음 (저장소 Secrets 에 GEMINI_API_KEY 등록 필요)", skip=True)
    last = None
    for model in gemini_candidates(p["model"], key):
        try:
            return _gemini_generate(p, model, key, system, user)
        except ModelUnavailable as ex:
            _dead_models.add(model)
            last = ex
            print(f"  · {model} 사용 불가 → 다음 후보", flush=True)
    raise ProviderError(f"사용 가능한 모델 없음 (마지막 오류: {last})", skip=True)


def _gemini_generate(p: dict, model: str, key: str, system: str, user: str) -> str:
    p["resolved"] = model
    url = f"{GEMINI_BASE}/models/{model}:generateContent"
    gen = {
        "temperature": p.get("temperature", 0.3),
        "responseMimeType": "application/json",
        "responseSchema": ITEM_SCHEMA,
    }
    # 번역에는 긴 추론이 필요 없다: 사고량을 줄이면 빠르고(타임아웃↓) 한 요청에 더 많이 담을 수 있다(일일 요청 수 절약).
    if p.get("thinking_level") and model not in _no_thinking:
        gen["thinkingConfig"] = {"thinkingLevel": p["thinking_level"]}
    body = {
        "systemInstruction": {"parts": [{"text": system}]},
        "contents": [{"role": "user", "parts": [{"text": user}]}],
        "generationConfig": gen,
    }
    r = requests.post(url, json=body, headers={"x-goog-api-key": key}, timeout=p.get("timeout", 180))
    if r.status_code == 400 and "thinking" in r.text.lower() and "thinkingConfig" in gen:
        _no_thinking.add(model)  # 이 모델은 thinkingLevel 미지원 → 빼고 다시
        return _gemini_generate(p, model, key, system, user)
    if r.status_code == 404:
        raise ModelUnavailable(f"HTTP 404: {r.text[:200]}")
    if r.status_code != 200:
        raise _http_error(r, "gemini")
    try:
        data = r.json()
        return "".join(part.get("text", "") for part in data["candidates"][0]["content"]["parts"])
    except (ValueError, KeyError, IndexError, TypeError):
        raise ProviderError(f"응답 형식 오류: {r.text[:300]}")


# ------------------------------------------------------------------ OpenAI 호환 (OpenRouter, Groq …)
_openai_models: dict[str, list[str]] = {}
_no_json_mode: set[str] = set()


def openai_candidates(p: dict, key: str) -> list[str]:
    """model 이 'auto' 면 {base_url}/models 에서 prefer 순서(부분 일치)로 후보를 고른다."""
    if p.get("model", "auto") != "auto":
        return [p["model"]] + list(p.get("fallback_models", []))
    base = p["base_url"].rstrip("/")
    if base not in _openai_models:
        r = requests.get(base + "/models", headers={"Authorization": f"Bearer {key}"}, timeout=30)
        if r.status_code != 200:
            raise _http_error(r, "openai")
        _openai_models[base] = [m.get("id", "") for m in r.json().get("data", [])]
    ids = [i for i in _openai_models[base] if i.endswith(p.get("require_suffix", ""))]
    out = []
    for pref in p.get("prefer", []):
        out += [i for i in ids if pref.lower() in i.lower() and i not in out and i not in _dead_models]
    if not out:
        raise ProviderError("조건에 맞는 모델 없음", skip=True)
    return out[:4]


def _call_openai(p: dict, system: str, user: str) -> str:
    key = os.environ.get(p.get("key_env", "OPENAI_API_KEY"), "")
    if not key:
        raise ProviderError(f"API 키 없음 ({p.get('key_env')})", skip=True)
    last = None
    for model in openai_candidates(p, key):
        try:
            return _openai_generate(p, model, key, system, user)
        except ModelUnavailable as ex:
            _dead_models.add(model)
            last = ex
            print(f"  · {model} 사용 불가 → 다음 후보", flush=True)
    raise ProviderError(f"사용 가능한 모델 없음 (마지막 오류: {last})", skip=True)


def _openai_generate(p: dict, model: str, key: str, system: str, user: str) -> str:
    p["resolved"] = model
    body = {
        "model": model,
        "temperature": p.get("temperature", 0.3),
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
    }
    if model not in _no_json_mode:
        body["response_format"] = {"type": "json_object"}
    r = requests.post(
        p["base_url"].rstrip("/") + "/chat/completions",
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
        json=body, timeout=p.get("timeout", 180),
    )
    if r.status_code == 400 and "response_format" in body and re.search(r"response_format|json", r.text, re.I):
        _no_json_mode.add(model)  # JSON 모드 미지원 모델 → 프롬프트만으로 JSON 요청
        return _openai_generate(p, model, key, system, user)
    if r.status_code == 404 or (r.status_code == 400 and re.search(r"no endpoints|not a valid model|model.*not found", r.text, re.I)):
        raise ModelUnavailable(f"HTTP {r.status_code}: {r.text[:200]}")
    if r.status_code != 200:
        raise _http_error(r, "openai")
    try:
        return r.json()["choices"][0]["message"]["content"]
    except (ValueError, KeyError, IndexError, TypeError):
        raise ProviderError(f"응답 형식 오류: {r.text[:300]}")


CALLERS = {"gemini": _call_gemini, "openai": _call_openai}


def provider_label(p: dict) -> str:
    return p.get("label") or f"{p['kind']}:{p['model']}"


def _system_prompt() -> str:
    guide = (HERE / "style_guide.md").read_text(encoding="utf-8")
    examples = json.loads((HERE / "examples.json").read_text(encoding="utf-8"))
    ex = "\n".join(json.dumps(e, ensure_ascii=False) for e in examples)
    return (
        f"{guide}\n\n## 문체 예시 (기존 게시물에서 고른 좋은 예)\n{ex}\n\n"
        "## 출력 형식\n"
        'JSON 객체 하나만 출력한다: {"items": [{"id", "title_src", "title_ko", "body_ko", "tag", "x_post"}]}. '
        "입력의 모든 항목에 대해 같은 id 로 하나씩, 입력 순서대로 출력한다."
    )


def _user_prompt(entries: list[Entry]) -> str:
    payload = [
        {
            "id": e.id,
            "source": {"aljazeera": "Al Jazeera (영어)", "cubadebate": "Cubadebate (스페인어, 쿠바 국영)",
                       "rt": "RT (영어, 러시아 국영)"}[e.src],
            "published_utc": e.published.strftime("%Y-%m-%d %H:%M"),
            "headline": e.headline,
            "text": e.text[:6000],
            "posts": e.posts[:2],
        }
        for e in entries
    ]
    return "다음 라이브블로그 항목들을 번역하라.\n" + json.dumps(payload, ensure_ascii=False, indent=1)


def _hangul_ratio(s: str) -> float:
    letters = re.findall(r"[A-Za-z\uac00-\ud7a3]", s)
    return sum(1 for c in letters if "\uac00" <= c <= "\ud7a3") / max(1, len(letters))


def validate(e: Entry, r: dict) -> str | None:
    """품질 검증. 문제가 있으면 사유 문자열."""
    title, body = (r.get("title_ko") or "").strip(), (r.get("body_ko") or "").strip()
    if not title or not body:
        return "빈 제목/본문"
    if r.get("tag") not in TAGS:
        return f"태그 오류: {r.get('tag')}"
    if _hangul_ratio(body) < 0.6 or _hangul_ratio(title) < 0.4:
        return "한국어 비율 낮음"
    min_len = min(60, int(len(e.text) * 0.15))
    if len(body) < min_len:
        return f"본문 너무 짧음({len(body)}자)"
    if len(body) > max(900, len(e.text)):
        return f"본문 너무 김({len(body)}자)"
    if not e.headline and not (r.get("title_src") or "").strip():
        return "원문 제목 없음"
    if e.posts and not r.get("x_post"):
        return "X 게시물 번역 누락"
    return None


def _parse_items(raw: str) -> list:
    raw = raw.strip()
    raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw)
    if not raw.startswith("{"):  # 앞뒤 설명이 붙은 경우 JSON 부분만
        m = re.search(r"\{.*\}", raw, re.S)
        raw = m.group(0) if m else raw
    return json.loads(raw)["items"]


# 마지막 translate() 호출의 '예상 밖 오류' 수(5xx 재시도 실패, 네트워크 오류, 응답 형식 오류, 품질 탈락).
# 0 이면 실패 원인이 한도 소진·대기 같은 예상된 상황뿐이라는 뜻 → 호출자가 실패 알림을 내지 않아도 됨.
LAST_UNEXPECTED = 0


def translate(entries: list[Entry], providers: list[dict], batch_size: int = 3, log=print,
              waited: dict[str, float] | None = None, deadline: float | None = None,
              blocked: dict[str, str] | None = None) -> tuple[dict[str, dict], set[str]]:
    """entries -> ({id: 결과 dict}, 품질 검증에서 떨어진 id 집합).

    waited   항목별 대기 시간(분). 공급자의 min_pending_minutes 만큼 기다린 항목만 그 공급자에 넘긴다.
    deadline 이 시각(time.time())이 지나면 새 요청을 시작하지 않는다.
    blocked  {공급자 label: ISO 시각} — 그 시각까지 호출하지 않는다. 일일 한도 소진 시 이 dict 에 기록
             (호출자가 state.json 에 저장해 다음 실행에도 유지).
    끝까지 실패한 항목은 결과에 없다(다음 실행에서 재시도).
    """
    global LAST_UNEXPECTED
    LAST_UNEXPECTED = 0
    system = _system_prompt()
    waited = waited or {}
    blocked = blocked if blocked is not None else {}
    done: dict[str, dict] = {}
    rejected: set[str] = set()
    tried: dict[str, set[int]] = {e.id: set() for e in entries}  # 품질 탈락한 공급자는 그 항목에 다시 쓰지 않음
    out_for_run: set[int] = set()
    fails: dict[int, int] = {}
    pending = list(entries)

    while pending:
        if deadline and time.time() > deadline:
            log(f"  · 시간 예산 초과 — 남은 {len(pending)}건은 다음 실행에서 처리")
            break
        progressed = False
        for pi, p in enumerate(providers):
            if pi in out_for_run:
                continue
            label = provider_label(p)
            until = blocked.get(label)
            if until and datetime.fromisoformat(until) > datetime.now(timezone.utc):
                log(f"  · {label} 한도 소진 — {datetime.fromisoformat(until).astimezone(KST):%m-%d %H:%M} KST까지 건너뜀")
                out_for_run.add(pi)
                continue
            min_wait = p.get("min_pending_minutes", 0)
            cand = [e for e in pending if pi not in tried[e.id]]
            ready = [e for e in cand if waited.get(e.id, 0) >= min_wait]
            if not ready:
                if cand:
                    log(f"  · {label} 보류 (대기 {min_wait}분 미만 — 다음 실행에서 상위 모델 재시도)")
                out_for_run.add(pi)
                continue
            batch = ready[: p.get("batch_size", batch_size)]

            items, name = None, label
            for attempt in (1, 2):
                try:
                    t0 = time.time()
                    raw = CALLERS[p["kind"]](p, system, _user_prompt(batch))
                    name = f"{p['kind']}:{p.get('resolved', p['model'])}"
                    items = _parse_items(raw)
                    break
                except ProviderError as ex:
                    if ex.skip:
                        out_for_run.add(pi)
                        if "API 키 없음" in str(ex) and p.get("optional"):
                            break  # 선택 공급자의 키 없음은 조용히 건너뜀
                        if "API 키 없음" in str(ex):
                            LAST_UNEXPECTED += 1  # 필수 공급자 키 누락은 알림 대상
                        log(f"  ✗ {label}: {str(ex)[:200]}")
                        break
                    log(f"  ✗ {label}: {str(ex)[:200]}")
                    if ex.until:
                        blocked[label] = ex.until.isoformat(timespec="seconds")
                        out_for_run.add(pi)
                        log(f"    → {ex.until.astimezone(KST):%m-%d %H:%M} KST까지 이 공급자 차단, 다음 공급자로")
                        break
                    if attempt == 1 and ex.retry_after is not None and ex.retry_after <= 60:
                        log(f"    분당 한도 — {ex.retry_after:.0f}초 뒤 재시도")
                        time.sleep(ex.retry_after + 1)
                        continue
                    if attempt == 1 and ex.transient:
                        log("    10초 뒤 재시도")
                        time.sleep(10)
                        continue
                    break
                except (requests.RequestException, json.JSONDecodeError, KeyError, TypeError) as ex:
                    log(f"  ✗ {label}: {str(ex)[:200]}")
                    break
            if items is None:
                if pi not in out_for_run:
                    LAST_UNEXPECTED += 1
                    fails[pi] = fails.get(pi, 0) + 1
                    if fails[pi] >= 2:
                        out_for_run.add(pi)
                        log(f"    {label}: 이번 실행에서 2회 실패 — 제외")
                continue

            by_id = {it.get("id"): it for it in items if isinstance(it, dict)}
            ok = 0
            for e in batch:
                r = by_id.get(e.id)
                reason = "응답 누락" if r is None else validate(e, r)
                if reason:
                    log(f"  ✗ {name} {e.id}: {reason}")
                    LAST_UNEXPECTED += 1
                    rejected.add(e.id)
                    tried[e.id].add(pi)
                else:
                    r["model"] = name
                    done[e.id] = r
                    ok += 1
            log(f"  ✓ {name}: {ok}/{len(batch)}건 ({time.time() - t0:.1f}s)")
            pending = [e for e in pending if e.id not in done]
            progressed = True
            break  # 남은 항목은 다시 최고 품질 공급자부터
        if not progressed:
            break
    return done, rejected - done.keys()
