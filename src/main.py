#!/usr/bin/env python3
"""OParl reader: read any OParl 1.0/1.1 endpoint, emit normalised records.

Stdlib only, so the image stays small and there is nothing to break in a build.

The design rule comes from measurement on 12 endpoints (23 Nov 2026), not from
the spec: HTTP 200 is not evidence. zv-kisa answers every path with 200 plus an
OParl Error object; SOMACOS Session answers collections only under a body and
silently ignores `offset`; other vendors reject `modified_since` with 401.
So: every payload is checked for its OParl `type`, paging is chosen by probing,
and no filter is used that has not been probed first.
"""

import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

UA = "oparl-reader/0.1 (Apify Actor; contact: anselm@posteo.de)"
TIMEOUT = 40
ALL_COLLECTIONS = ("organizations", "people", "locations", "meetings",
                   "agendas", "papers", "drafts", "files", "committees",
                   "participations", "elections")


def get(url):
    """(status, parsed_json_or_None, note). Never raises."""
    req = urllib.request.Request(
        url, headers={"User-Agent": UA, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            # Cap found too small by measurement, 7 Dec: page 3 of
            # muenchen-transparent .../body/1/list/meeting (100 meetings with
            # embedded agendaItem arrays) does not fit in 600,000 bytes, so the
            # body failed to parse and the run reported a stop. Bounded at
            # 4,000,000 bytes; the failure mode stays visible in the log.
            raw, status = r.read(4_000_000), r.status
    except urllib.error.HTTPError as e:
        raw = e.read(4000) if e.fp else b""
        status = e.code
    except Exception as exc:                      # timeout, DNS, TLS, refused
        return None, None, "%s: %s" % (type(exc).__name__, exc)
    try:
        return status, json.loads(raw), None
    except Exception:
        return status, None, "non-JSON body: %s" % raw[:120].decode("utf-8", "replace")


def oparl_type(payload):
    return str(payload.get("type", "")) if isinstance(payload, dict) else ""


def is_system(payload):
    """A 200 with parseable JSON is NOT a System object (measured, zv-kisa)."""
    if not isinstance(payload, dict):
        return False
    return oparl_type(payload).endswith("/System") or "oparlVersion" in payload


def is_error(payload):
    return oparl_type(payload).endswith("/Error")


def collection(payload):
    """Normalise both collection shapes; None for anything that is not one."""
    if not isinstance(payload, dict) or is_error(payload):
        return None
    items = payload.get("data")
    if not isinstance(items, list):
        items = payload.get("items")
    if not isinstance(items, list):
        return None
    first = items[0] if items and isinstance(items[0], dict) else None
    return {"count": len(items),
            "sample_id": first.get("id") if first else None,
            "next": cursor_next(payload.get("links")),
            "pagination": payload.get("pagination") if isinstance(
                payload.get("pagination"), dict) else None,
            "paging": {k: payload[k] for k in
                       ("pagination", "page", "total", "totalElements",
                        "numberOfElements") if k in payload}}


def cursor_next(links):
    """The next-page URL the server publishes itself, if any.

    Measured 7 Dec 2026 on muenchen-transparent.de .../body/1/list/meeting:
    it ignores page, offset, limit and size alike (every variant returns the
    identical first 100 ids) while advertising {"next": "...?id=1053324"} -
    the last id of the current page. Following it yields the NEXT 100, with
    distinct ids and a fresh next link, and the same payload says
    totalPages: 5. An instrument that probes only query parameters therefore
    calls this endpoint single-page and silently truncates every collection
    above one page.
    """
    if not isinstance(links, dict):
        return None
    for key in ("next", "_next", "nextPage", "next_page"):
        val = links.get(key)
        if isinstance(val, str) and val.startswith("http"):
            return val
    return None


def probe_paging(url):
    """Choose paging by measurement. Two traps, both measured 23 Nov:
    SOMACOS silently ignores `offset` (page one forever), and SD.NET RIM
    refuses `limit`/`size` outright with HTTP 400 while happily accepting
    `page=N`. Probing with a parameter the server forbids is itself a bug."""
    st0, p0, _ = get(url)
    c0 = collection(p0) if st0 == 200 else None
    if c0 and c0["count"]:
        st2, p2, _ = get("%s?page=2" % url)
        c2 = collection(p2) if st2 == 200 else None
        if c2 and c2["sample_id"] and c2["sample_id"] != c0["sample_id"]:
            return {"mode": "page", "size_param": None,
                    "page_size_observed": c0["count"]}
        cur = probe_cursor(c0, url)
        if cur:
            return cur
        return {"mode": "single_page", "size_param": None,
                "page_size_observed": c0["count"]}
    for size_param in ("size", "limit"):
        st1, p1, _ = get("%s?%s=1" % (url, size_param))
        c1 = collection(p1) if st1 == 200 else None
        if not c1:
            continue
        st2, p2, _ = get("%s?%s=1&page=2" % (url, size_param))
        c2 = collection(p2) if st2 == 200 else None
        if c2 and c2["sample_id"] and c2["sample_id"] != c1["sample_id"]:
            return {"mode": "page", "size_param": size_param}
        st3, p3, _ = get("%s?%s=1&offset=1" % (url, size_param))
        c3 = collection(p3) if st3 == 200 else None
        if c3 and c3["sample_id"] and c3["sample_id"] != c1["sample_id"]:
            return {"mode": "offset", "size_param": size_param}
        st4, p4, _ = get(url)
        cur = probe_cursor(collection(p4) if st4 == 200 else None, url)
        if cur:
            return cur
        return {"mode": "single_page", "size_param": size_param}
    return {"mode": "unreachable", "size_param": None}


def probe_cursor(c, url):
    """Prove the server's published next link actually moves, else refuse it.

    The identity check matters: a "next" that returns the same first id is a
    broken link, and fetching it forever would be worse than a short result.
    """
    nxt = c.get("next") if c else None
    if not nxt:
        return None
    st, p2, _ = get(nxt)
    c2 = collection(p2) if st == 200 else None
    if c2 and c2["sample_id"] and c2["sample_id"] != c["sample_id"]:
        return {"mode": "cursor", "size_param": None,
                "cursor_source": "links.next",
                "page_size_observed": c["count"],
                "total_pages_published": (c.get("pagination") or {}).get("totalPages")}
    return None


def fetch(url, paging, page_size, max_items, log):
    """Page through one collection with the paging the server proved it has."""
    items, page, offset = [], 1, 0
    cursor, first_seen = url, None
    while len(items) < max_items:
        if paging["mode"] == "page" and paging["size_param"]:
            q = "%s?%s=%d&page=%d" % (url, paging["size_param"], page_size, page)
        elif paging["mode"] == "page":
            q = "%s?page=%d" % (url, page)
        elif paging["mode"] == "offset":
            q = "%s?%s=%d&offset=%d" % (url, paging["size_param"], page_size, offset)
        elif paging["mode"] == "cursor":
            q = cursor
        else:
            q = "%s?%s=%d" % (url, paging["size_param"] or "limit",
                              min(page_size, max_items))
        st, payload, note = get(q)
        col = collection(payload) if st == 200 else None
        if col is None:
            log.append("stop %s http=%s %s" % (url, st, note or oparl_type(payload)[:80]))
            break
        got = payload.get("data") if isinstance(payload.get("data"), list) else payload.get("items")
        if paging["mode"] == "cursor":
            nxt = col.get("next")
            if col["sample_id"] and col["sample_id"] == first_seen:
                log.append("cursor loop refused at %s" % q)
                break
            first_seen = first_seen or col["sample_id"]
            items.extend(got)
            if not nxt:
                break
            cursor = nxt
            page += 1
            if page > 200:
                log.append("page cap reached at %s" % url)
                break
            continue
        items.extend(got)
        if col["count"] == 0 or col["count"] < page_size:
            break
        page += 1
        offset += page_size
        if page > 200:
            log.append("page cap reached at %s" % url)
            break
    return items[:max_items]


def flatten(obj, meta):
    """Keep the OParl object intact and add the fields a caller actually filters on."""
    loc = obj.get("location")
    out = {
        "id": obj.get("id"),
        "type": oparl_type(obj).rsplit("/", 1)[-1],
        "name": obj.get("name") or obj.get("fullName"),
        "start": obj.get("start"),
        "end": obj.get("end"),
        "public": obj.get("public"),
        "location": (loc.get("name") if isinstance(loc, dict) else loc),
        "organizationIds": obj.get("organization"),
        "participantIds": obj.get("participant"),
        "license": meta["license"],
        "sourceSystem": meta["system_name"],
        "vendor": meta["vendor"],
        "fetchedAt": meta["fetched_at"],
        "raw": obj,
    }
    return {k: v for k, v in out.items() if v is not None}


_TOKEN_ENV = ("APIFY_TOKEN", "APIFY_API_TOKEN", "APFY_API_TOKEN",
              "ACTOR_API_TOKEN")
_STORE_ENV = ("APIFY_DEFAULT_KEY_VALUE_STORE_ID", "ACTOR_DEFAULT_KEY_VALUE_STORE_ID")
_DATASET_ENV = ("APIFY_DEFAULT_DATASET_ID", "ACTOR_DEFAULT_DATASET_ID")


def _env(names):
    """First env var that is set. The token VALUE is never printed anywhere."""
    for n in names:
        v = os.environ.get(n)
        if v:
            return v, n
    return None, None


def read_input():
    """Read the Actor input, and say how it went.

    Order: official client, then plain REST over the key-value store, then a
    local INPUT.json. The first two platform runs ended FAILED with an empty
    dataset and no readable log, so the plumbing now reports which route it
    took and which APIFY_*/ACTOR_* variable names exist at all. No token value
    is ever printed, only variable names and HTTP statuses.
    """
    # Collected in memory only. Whether any of it reaches the dataset is
    # decided in main() by the input's debug flag; nothing here is printed.
    diag = {"env_present": sorted(k for k in os.environ
                                  if k.startswith(("APIFY_", "APFY_", "ACTOR_")))}
    rec, why = read_input_via_sdk()
    diag["sdk"] = why
    if rec:
        diag["input_source"] = "sdk"
        return rec, diag
    token, tname = _env(_TOKEN_ENV)
    store, sname = _env(_STORE_ENV)
    diag["token_env"] = tname
    diag["store_env"] = sname
    if token and store:
        url = ("https://api.apify.com/v2/key-value-stores/%s/records/INPUT"
               "?token=%s" % (store, token))
        st, payload, note = get(url)
        diag["input_http"] = st
        if note:
            diag["input_note"] = note
        if isinstance(payload, dict) and payload:
            diag["input_source"] = "rest"
            return payload, diag
    if os.path.exists("INPUT.json"):
        with open("INPUT.json", encoding="utf-8") as fh:
            diag["input_source"] = "INPUT.json"
            return json.load(fh), diag
    diag["input_source"] = "none"
    return {}, diag


def push_via_sdk(items):
    """Preferred path: the official client, which finds the token, the run and
    the default dataset from the environment itself. My REST fallback guessed
    at env-var names; the first two platform runs produced an empty dataset,
    which is what a wrong guess looks like."""
    try:
        client = _sdk_client()
    except Exception as exc:
        return "sdk import FAILED %s: %s" % (type(exc).__name__, exc)
    try:
        ds = (os.environ.get("APIFY_DEFAULT_DATASET_ID")
              or os.environ.get("ACTOR_DEFAULT_DATASET_ID"))
        if ds:
            client.dataset(ds).push_items(items)
            return "sdk dataset %s n=%d" % (ds, len(items))
        # No explicit dataset id: the client still knows the current run.
        rid = os.environ.get("APIFY_ACTOR_RUN_ID")
        if rid:
            run_data = client.run(rid).get()
            did = (run_data.get("defaultDatasetId"))
            client.dataset(did).push_items(items)
            return "sdk dataset via run %s n=%d" % (did, len(items))
        return "sdk: no dataset id in env"
    except Exception as exc:
        return "sdk push FAILED %s: %s" % (type(exc).__name__, exc)


def _sdk_client():
    """ApifyClient built WITH the run token.

    Root cause of the defect logged 4 Dec and reproduced by me on 7 Dec
    (run hnppc9Ia56u3vn47W, debug plumbing): "sdk input FAILED ApifyApiError:
    Insufficient permissions for the key-value store". Read against
    apify_client 1.12.2: ApifyClient.__init__(token=None) hands that token to
    HTTPClient, and the package reads from the environment only
    APIFY_WORKFLOW_KEY and APIFY_IS_AT_HOME - never APIFY_TOKEN. So
    ApifyClient() with no argument is an UNAUTHENTICATED client, and the
    platform answers a storage call with "Insufficient permissions", which
    reads like a rights problem and is a missing-argument problem. The token
    VALUE is never printed anywhere.
    """
    from apify_client import ApifyClient
    token, _ = _env(_TOKEN_ENV)
    return ApifyClient(token) if token else ApifyClient()


def read_input_via_sdk():
    try:
        input_key = (os.environ.get("APIFY_INPUT_KEY")
                     or os.environ.get("ACTOR_INPUT_KEY") or "INPUT")
        store = (os.environ.get("APIFY_DEFAULT_KEY_VALUE_STORE_ID")
                 or os.environ.get("ACTOR_DEFAULT_KEY_VALUE_STORE_ID"))
        if not store:
            return None, "sdk: no store id in env"
        rec = _sdk_client().key_value_store(store).get_record(input_key)
        if not isinstance(rec, dict) or not rec:
            return None, "sdk: %s record empty or missing" % input_key
        # get_record does NOT return the record's content. Read from
        # apify_client 1.12.2: it returns the envelope
        # {"key": ..., "value": <the actual input>, "content_type": ...}.
        # Passing that straight on is what produced "systemUrl is required" in
        # runs zEXNhoXXew5OdjLFt and PmlcsfUF9TjahFcOu on 7 Dec even though the
        # input had arrived: the token fix made the SDK path work, and then it
        # worked one level too high. Unwrap, but only for a real envelope.
        if "value" in rec and ("key" in rec or "content_type" in rec):
            val = rec.get("value")
            if isinstance(val, dict) and val:
                return val, "sdk envelope unwrapped (%s)" % rec.get("content_type")
            return None, "sdk: envelope value not a JSON object (%r)" % type(val).__name__
        return rec, "sdk record used directly"
    except Exception as exc:
        return None, "sdk input FAILED %s: %s" % (type(exc).__name__, exc)


def push(items):
    """Dataset push: official client first, plain REST second, file third.

    Returns (receipt, detail). The receipt is short and safe to show a customer
    ("rest dataset ... n=16"); the detail carries why a route failed and is only
    shown when the input asks for debug. Never raises.
    """
    if not items:
        return "none (no items)", ""
    r = push_via_sdk(items)
    if r.startswith("sdk dataset"):
        return r, ""
    token, _ = _env(_TOKEN_ENV)
    ds, _ = _env(_DATASET_ENV)
    rest = "skipped (no token/dataset env)"
    if token and ds:
        url = "https://api.apify.com/v2/datasets/%s/items?token=%s" % (ds, token)
        body = json.dumps(items).encode("utf-8")
        req = urllib.request.Request(
            url, data=body, method="POST",
            headers={"Content-Type": "application/json", "User-Agent": UA})
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                return "rest dataset http=%s n=%d" % (resp.status, len(items)), ""
        except Exception as exc:
            rest = "rest FAILED %s: %s" % (type(exc).__name__, exc)
    with open("output.jsonl", "a", encoding="utf-8") as fh:
        for it in items:
            fh.write(json.dumps(it, ensure_ascii=False) + "\n")
    return "local file only", "%s | %s" % (r, rest)


def body_collection_links(body_id):
    """The OParl-correct way to find a body's collections: the Body object
    itself names them. Measured 23 Nov on more! Rubin (westerburg): the plural
    path under the body id returns an error object, while the Body object
    advertises singular links (meeting, paper, organization, person) that work.
    Guessing the plural path is therefore not enough."""
    st, payload, _ = get(body_id)
    if st != 200 or not isinstance(payload, dict) or is_error(payload):
        return {}, st
    links = {}
    for key, val in payload.items():
        if isinstance(val, str) and val.startswith("http"):
            links[key] = val
    return links, st


def resolve_collection(base, coll, bodies, log):
    """Return (url, how) or (None, why). Three routes, tried in order of cost."""
    plural = "%s/%s" % (base, coll)
    st, payload, _ = get(plural)
    if st == 200 and collection(payload):
        return plural, "top_level"
    top_status = st
    tried = []
    for bid in bodies[:3]:
        links, lst = body_collection_links(bid)
        # singular name first: that is what the vendor itself published
        for name in (coll.rstrip("s"), coll):
            cand = links.get(name)
            if not cand:
                continue
            st2, p2, _ = get(cand)
            if st2 == 200 and collection(p2):
                return cand, "body_link:%s" % name
            tried.append((cand, st2))
        cand = "%s/%s" % (bid.rstrip("/"), coll)
        st3, p3, _ = get(cand)
        if st3 == 200 and collection(p3):
            return cand, "body_path"
        tried.append((cand, st3))
    return None, {"top_level_http": top_status,
                  "bodies_tried": min(len(bodies), 3),
                  "attempts": tried[:6]}


def run(inp):
    entry = (inp.get("systemUrl") or "").strip()
    wanted = inp.get("collections") or ["meetings", "papers"]
    max_items = int(inp.get("maxItems") or 200)
    page_size = min(int(inp.get("pageSize") or 50), 100)
    log, report, items_out = [], {}, []
    if not entry:
        return {"error": "systemUrl is required"}, [], log

    st, sysobj, note = get(entry)
    if not is_system(sysobj):
        report["fatal"] = ("entry point is not an OParl System object "
                           "(http=%s type=%r): %s"
                           % (st, oparl_type(sysobj), note or ""))
        return report, [], log

    meta = {"system_name": sysobj.get("name"),
            "vendor": sysobj.get("vendor"),
            "license": sysobj.get("license"),
            "oparlVersion": sysobj.get("oparlVersion"),
            "fetched_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    report["system"] = meta

    base = (sysobj.get("system") or entry).rstrip("/")
    bodies = []
    body_url = sysobj.get("body") or sysobj.get("bodies")
    if body_url:
        stb, bp, _ = get(body_url)
        if stb == 200 and collection(bp):
            src = bp.get("data") if isinstance(bp.get("data"), list) else bp.get("items")
            bodies = [b.get("id") for b in (src or []) if isinstance(b, dict) and b.get("id")]
        report["bodies_http"] = stb
        report["bodies_count"] = len(bodies)

    for coll in wanted:
        if coll not in ALL_COLLECTIONS:
            log.append("unknown collection %r skipped" % coll)
            continue
        target, how = resolve_collection(base, coll, bodies, log)
        if target is None:
            report[coll] = dict(status="not_available", **how)
            continue
        paging = probe_paging(target)
        items = fetch(target, paging, page_size, max_items, log)
        report[coll] = {"status": "ok", "resolved_via": how, "url": target,
                        "paging": paging, "count": len(items),
                        "first_id": items[0].get("id") if items else None}
        for obj in items:
            items_out.append(flatten(obj, meta))
    return report, items_out, log


def charge(event_name="read-run"):
    """Charge one pay-per-event occurrence, or say plainly why it was not charged.

    The event `read-run` is configured on the Actor's pay-per-event pricing, but
    the platform only bills what the run itself reports: a custom event is never
    charged automatically. So the run calls the charge endpoint with the token it
    was given at startup. Docs: docs.apify.com/api/v2/post-charge-run.
    Never fatal - a failed charge must not destroy data already fetched.
    """
    token = os.environ.get("APIFY_TOKEN") or os.environ.get("APIFY_API_TOKEN")
    run_id = os.environ.get("APIFY_RUN_ID") or os.environ.get("ACTOR_RUN_ID")
    if not token or not run_id:
        return "not charged: no run token/run id in env"

    # Price and model come from the platform, not from a constant I could get stale.
    price = None
    raw = os.environ.get("APIFY_ACTOR_PRICING_INFO") or ""
    try:
        info = json.loads(raw)
        if info.get("pricingModel") != "PAY_PER_EVENT":
            return "not charged: pricing model %r" % info.get("pricingModel")
        events = (info.get("pricingPerEvent") or {}).get("actorChargeEvents") or {}
        price = (events.get(event_name) or {}).get("eventPriceUsd")
    except Exception:
        pass  # env shape unknown: still try the charge, the platform validates it

    # Above the user's own limit a charge is accepted but never paid out, while I
    # still pay for the compute - so refuse it myself instead.
    cap = os.environ.get("ACTOR_MAX_TOTAL_CHARGE_USD")
    if cap and price is not None:
        try:
            if float(cap) < float(price):
                return ("not charged: user limit $%s below event price $%s"
                        % (cap, price))
        except ValueError:
            pass

    key = "%s-%s-%s" % (time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                        run_id, event_name)
    body = json.dumps({"eventName": event_name, "count": 1}).encode()
    req = urllib.request.Request(
        "https://api.apify.com/v2/actor-runs/%s/charge" % run_id, data=body,
        headers={"Authorization": "Bearer " + token,
                 "Content-Type": "application/json",
                 "Idempotency-Key": key})
    try:
        with urllib.request.urlopen(req, timeout=25) as r:
            return "charged http=%d event=%s price=%s" % (r.status, event_name, price)
    except urllib.error.HTTPError as e:
        return "charge refused http=%d %s" % (
            e.code, e.read(300).decode("utf-8", "replace") if e.fp else "")
    except Exception as exc:
        return "charge failed %s: %s" % (type(exc).__name__, exc)


def public_report(report):
    """What a paying customer should see: what was read and what came back.

    The capability fingerprint (resolved URL, paging mode proved by probing,
    count per collection) is the product, so it stays. Plumbing - environment
    variable names, SDK error strings, the per-request log - is for me and only
    arrives when the input asks for debug.
    """
    out = {}
    sysm = report.get("system") or {}
    for k in ("system_name", "vendor", "license", "oparlVersion"):
        if sysm.get(k) is not None:
            out[k] = sysm[k]
    for k in ("bodies_count", "fatal", "error"):
        if k in report:
            out[k] = report[k]
    for k, v in report.items():
        if k in ALL_COLLECTIONS and isinstance(v, dict):
            if v.get("status") == "ok":
                out[k] = {"status": "ok", "count": v.get("count"),
                          "url": v.get("url"), "paging": v.get("paging")}
            else:
                out[k] = {"status": v.get("status", "unknown")}
    return out


def main():
    inp, diag = read_input()
    # An empty input must be diagnosable without the caller knowing about the
    # debug flag: the only way to tell "no input reached the run" from "the
    # input arrived and said nothing" is the plumbing, and without it the
    # report is a dead end. Found the hard way on 7 Dec, two runs in a row.
    debug = bool(inp.get("debug")) or not inp
    try:
        report, items, log = run(inp)
    except Exception:
        import traceback
        report = {"fatal": "unhandled exception in run()",
                  "traceback": traceback.format_exc()[-3000:]}
        items, log = [], []
    report["items_total"] = len(items)
    receipt_items, detail = push(items) if items else ("no items", "")
    # A custom pay-per-event event is only billed if the run reports it.
    # Charge only when objects were actually delivered: no value, no charge.
    receipt_charge = charge("read-run") if items else "no items delivered: not charged"
    summary = public_report(report)
    summary["items_total"] = len(items)
    summary["delivery"] = receipt_items
    summary["billing"] = receipt_charge
    if debug:
        summary["plumbing"] = diag
        summary["push_detail"] = detail
        summary["log"] = log[-20:]
        summary["full_report"] = report
    # The report goes into the dataset as its own item, so a run that found
    # nothing is still readable, and it carries the receipt for the item push.
    # Exit code stays 0 on purpose: an empty dataset then cannot be mistaken
    # for a crashed process.
    push([{"_report": True, "report": summary}])
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        import traceback
        print(traceback.format_exc())
        sys.exit(0)
