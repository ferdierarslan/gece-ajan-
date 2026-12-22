from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from html.parser import HTMLParser
import html
import json
import os
import re
import smtplib
import ssl
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET


USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
TZ_TR = timezone(timedelta(hours=3))


def log(message: str) -> None:
    print(message, flush=True)


def fetch_bytes(url: str, retries: int = 2, timeout: int = 30) -> bytes:
    last_error = None
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(
                url,
                headers={
                    "User-Agent": USER_AGENT,
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                },
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except Exception as exc:
            last_error = exc
            if attempt < retries:
                time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"Fetch failed ({url}): {last_error}")


def decode_html(data: bytes, url: str) -> str:
    if "/eskiler/" in url:
        return data.decode("windows-1254", errors="replace")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("windows-1254", errors="replace")


class TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.skip_depth = 0
        self.chunks: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in ("script", "style", "noscript", "svg"):
            self.skip_depth += 1
        elif tag in ("p", "br", "div", "li", "tr", "h1", "h2", "h3", "h4", "article", "section"):
            self.chunks.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style", "noscript", "svg") and self.skip_depth > 0:
            self.skip_depth -= 1
        elif tag in ("p", "div", "li", "tr", "h1", "h2", "h3", "h4", "article", "section"):
            self.chunks.append("\n")

    def handle_data(self, data: str) -> None:
        if self.skip_depth == 0:
            self.chunks.append(data)

    def get_text(self) -> str:
        raw = html.unescape("".join(self.chunks))
        lines = [re.sub(r"\s+", " ", line).strip() for line in raw.splitlines()]
        text = "\n".join(line for line in lines if line)
        return re.sub(r"\n{3,}", "\n\n", text).strip()


def html_to_text(raw_html: str) -> str:
    parser = TextExtractor()
    parser.feed(raw_html)
    return parser.get_text()


class FihristParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.in_item = False
        self.item_depth = 0
        self.current_href: str | None = None
        self.current_parts: list[str] = []
        self.items: list[tuple[str, str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = dict(attrs)
        cls = attr_map.get("class") or ""
        if not self.in_item and "fihrist-item" in cls.split():
            self.in_item = True
            self.item_depth = 1
            self.current_href = None
            self.current_parts = []
            return
        if self.in_item:
            self.item_depth += 1
            if tag == "a" and self.current_href is None:
                self.current_href = attr_map.get("href") or ""

    def handle_endtag(self, tag: str) -> None:
        if not self.in_item:
            return
        if tag == "a" and self.current_href is not None:
            title = re.sub(r"\s+", " ", html.unescape("".join(self.current_parts))).strip()
            title = re.sub(r"^[–—\-]+\s*", "", title).strip()
            if self.current_href and title:
                url = urllib.parse.urljoin("https://www.resmigazete.gov.tr", self.current_href)
                self.items.append((title, url))
            self.current_href = None
            self.current_parts = []
        self.item_depth -= 1
        if self.item_depth <= 0:
            self.in_item = False

    def handle_data(self, data: str) -> None:
        if self.in_item and self.current_href is not None:
            self.current_parts.append(data)


def clean_summary(text: str, limit: int = 200) -> str:
    cleaned = re.sub(r"\s+", " ", html_to_text(text or "")).strip()
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: limit - 1].rstrip() + "…"


def read_lines_file(path: str) -> list[str]:
    if not os.path.exists(path):
        return []
    with open(path, "r", encoding="utf-8") as f:
        return [line.strip() for line in f if line.strip() and not line.strip().startswith("#")]


def parse_rss_items(xml_bytes: bytes, source_name: str, limit: int, default_date: str) -> list[dict]:
    root = ET.fromstring(xml_bytes)
    items: list[dict] = []
    entries = root.findall(".//item")
    if not entries:
        entries = root.findall(".//{http://www.w3.org/2005/Atom}entry")

    for entry in entries[:limit]:
        title = ""
        link = ""
        date_str = default_date
        desc = ""

        title_el = entry.find("title")
        if title_el is None:
            title_el = entry.find("{http://www.w3.org/2005/Atom}title")
        if title_el is not None and title_el.text:
            title = re.sub(r"\s+", " ", html.unescape(title_el.text)).strip()

        link_el = entry.find("link")
        if link_el is not None:
            link = (link_el.text or link_el.attrib.get("href") or "").strip()
        else:
            atom_link = entry.find("{http://www.w3.org/2005/Atom}link")
            if atom_link is not None:
                link = (atom_link.attrib.get("href") or "").strip()

        for tag_name in ("pubDate", "dc:date", "updated", "{http://www.w3.org/2005/Atom}updated"):
            el = entry.find(tag_name)
            if el is not None and el.text:
                date_str = el.text.strip()[:25]
                break

        for tag_name in ("description", "summary", "{http://www.w3.org/2005/Atom}summary"):
            el = entry.find(tag_name)
            if el is not None and el.text:
                desc = clean_summary(el.text, 200)
                break

        if title and link:
            items.append(
                {
                    "title": title,
                    "url": link,
                    "date": date_str,
                    "source": source_name,
                    "summary": desc,
                }
            )
    return items


def fetch_seen_urls(repo: str, token: str) -> set[str]:
    if not repo or not token:
        return set()
    url = f"https://api.github.com/repos/{repo}/issues?state=all&per_page=7"
    req = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "User-Agent": USER_AGENT,
        },
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        issues = json.loads(resp.read().decode("utf-8"))

    urls: set[str] = set()
    url_pattern = re.compile(r"https?://[^\s\)\]>\"']+")
    for issue in issues:
        body = issue.get("body") or ""
        for match in url_pattern.findall(body):
            urls.add(match.rstrip(".,;:"))
    return urls


def call_gemini_once(api_key: str, model: str, prompt: str) -> str:
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    payload = json.dumps({"contents": [{"parts": [{"text": prompt}]}]}).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        headers={
            "x-goog-api-key": api_key,
            "Content-Type": "application/json",
            "User-Agent": USER_AGENT,
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=180) as resp:
        data = json.loads(resp.read().decode("utf-8"))

    candidates = data.get("candidates") or []
    if not candidates:
        raise RuntimeError(f"Empty Gemini candidates: {data}")
    parts = ((candidates[0].get("content") or {}).get("parts")) or []
    text = "".join(p.get("text", "") for p in parts if isinstance(p, dict) and "text" in p).strip()
    if not text:
        raise RuntimeError("Empty Gemini text response.")
    return text


def call_gemini_with_retry(api_key: str, primary_model: str, fallback_model: str, prompt: str) -> tuple[str, str]:
    last_error = None
    for attempt in range(3):
        try:
            text = call_gemini_once(api_key, primary_model, prompt)
            return text, primary_model
        except Exception as exc:
            last_error = exc
            log(f"Gemini hatası ({primary_model}, deneme {attempt + 1}/3): {exc}")
            if attempt < 2:
                time.sleep(20)

    if fallback_model and fallback_model != primary_model:
        try:
            log(f"Yedek Gemini modeli deneniyor: {fallback_model}...")
            text = call_gemini_once(api_key, fallback_model, prompt)
            return text, fallback_model
        except Exception as exc:
            last_error = exc
            log(f"Yedek Gemini modeli de hata verdi ({fallback_model}): {exc}")

    raise RuntimeError(f"Gemini çağrısı başarısız: {last_error}")


def extract_json_array(raw_text: str) -> list[dict]:
    start = raw_text.find("[")
    if start == -1:
        raise ValueError("JSON dizisi bulunamadı.")
    depth = 0
    in_string = False
    escape = False
    end = -1
    for i in range(start, len(raw_text)):
        ch = raw_text[i]
        if escape:
            escape = False
            continue
        if ch == "\\":
            escape = True
            continue
        if ch == '"':
            in_string = not in_string
            continue
        if not in_string:
            if ch == "[":
                depth += 1
            elif ch == "]":
                depth -= 1
                if depth == 0:
                    end = i + 1
                    break
    if end == -1:
        raise ValueError("JSON dizisi kapanmadı.")
    parsed = json.loads(raw_text[start:end])
    if not isinstance(parsed, list):
        raise ValueError("Beklenen JSON liste değil.")
    return parsed


def create_github_issue(repo: str, token: str, owner: str, title: str, body: str) -> str:
    url = f"https://api.github.com/repos/{repo}/issues"
    payload = {"title": title, "body": body}
    if owner:
        payload["assignees"] = [owner]
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
            "User-Agent": USER_AGENT,
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        result = json.loads(resp.read().decode("utf-8"))
    return result.get("html_url") or ""


def build_html_email(markdown_text: str, issue_url: str, title: str) -> str:
    lines = markdown_text.splitlines()
    html_lines = [f"<h2>{html.escape(title)}</h2>"]
    for line in lines:
        s = line.strip()
        if not s:
            continue
        if s.startswith("### "):
            html_lines.append(f"<h3>{html.escape(s[4:])}</h3>")
            continue
        m = re.match(r"^\*\*\[(.+?)\]\((https?://[^\s\)]+)\)\*\*(.*)$", s)
        if m:
            link_text = html.escape(m.group(1))
            href = html.escape(m.group(2))
            rest = html.escape(m.group(3))
            html_lines.append(f'<p><strong><a href="{href}">{link_text}</a></strong>{rest}</p>')
            continue
        escaped = html.escape(s)
        escaped = re.sub(
            r"\[([^\]]+)\]\((https?://[^\s\)]+)\)",
            r'<a href="\2">\1</a>',
            escaped,
        )
        html_lines.append(f"<p>{escaped}</p>")

    if issue_url:
        safe_issue = html.escape(issue_url)
        html_lines.append(f'<hr><p><a href="{safe_issue}">GitHub Issue Bağlantısı</a></p>')
    return "\n".join(html_lines)


def send_email(gmail_address: str, app_password: str, subject: str, plain_body: str, html_body: str) -> None:
    clean_password = app_password.replace(" ", "").strip()
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = gmail_address
    msg["To"] = gmail_address
    msg.set_content(plain_body)
    msg.add_alternative(html_body, subtype="html")

    context = ssl.create_default_context()
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, context=context, timeout=30) as server:
        server.login(gmail_address, clean_password)
        server.send_message(msg)


def main() -> None:
    now_tr = datetime.now(TZ_TR)
    date_iso = now_tr.strftime("%Y-%m-%d")
    date_tr = now_tr.strftime("%d.%m.%Y")

    github_repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    github_token = os.environ.get("GITHUB_TOKEN", "").strip()
    github_owner = os.environ.get("GITHUB_REPOSITORY_OWNER", "").strip()
    gemini_key = os.environ.get("GEMINI_API_KEY", "").strip()
    gemini_model = os.environ.get("GEMINI_MODEL", "gemini-4-hydrogen").strip() or "gemini-4-hydrogen"
    gemini_fallback = os.environ.get("GEMINI_FALLBACK_MODEL", "gemini-3.8-flash").strip() or "gemini-3.8-flash"
    gmail_address = os.environ.get("GMAIL_ADDRESS", "").strip()
    gmail_password = os.environ.get("GMAIL_APP_PASSWORD", "").strip()

    log("İlgi alanları okunuyor...")
    interests = read_lines_file("ilgi_alanlari.txt")
    if not interests:
        interests = ["Genel gündem"]
    log(f"{len(interests)} ilgi alanı okundu.")

    source_statuses: list[str] = []
    raw_items: list[dict] = []

    log("Resmî Gazete okunuyor...")
    rg_url = f"https://www.resmigazete.gov.tr/fihrist?tarih={date_iso}"
    try:
        rg_bytes = fetch_bytes(rg_url)
        rg_html = decode_html(rg_bytes, rg_url)
        parser = FihristParser()
        parser.feed(rg_html)
        rg_items = [
            {"title": t, "url": u, "date": date_tr, "source": "Resmî Gazete", "summary": ""}
            for t, u in parser.items
        ]
        raw_items.extend(rg_items)
        source_statuses.append(f"- Resmî Gazete: {len(rg_items)} madde")
        log(f"{len(rg_items)} madde alındı")
    except Exception as exc:
        source_statuses.append(f"- Resmî Gazete: HATA ({exc})")
        log(f"Resmî Gazete hatası: {exc}")

    log("OGM duyuruları okunuyor...")
    ogm_url = "https://ogm.meb.gov.tr/meb_iys_dosyalar/xml/rss_duyurular.xml"
    try:
        ogm_bytes = fetch_bytes(ogm_url)
        ogm_items = parse_rss_items(ogm_bytes, "OGM Duyurular", 15, date_tr)
        raw_items.extend(ogm_items)
        source_statuses.append(f"- OGM Duyurular: {len(ogm_items)} madde")
        log(f"{len(ogm_items)} madde alındı")
    except Exception as exc:
        source_statuses.append(f"- OGM Duyurular: HATA ({exc})")
        log(f"OGM hatası: {exc}")

    log("Google Haberler RSS taranıyor...")
    gn_count = 0
    gn_errors = 0
    for interest in interests:
        query = urllib.parse.quote(interest)
        gn_url = f"https://news.google.com/rss/search?q={query}+when:1d&hl=tr&gl=TR&ceid=TR:tr"
        try:
            gn_bytes = fetch_bytes(gn_url)
            items = parse_rss_items(gn_bytes, "Google Haberler", 5, date_tr)
            raw_items.extend(items)
            gn_count += len(items)
        except Exception as exc:
            gn_errors += 1
            log(f"Google Haberler hatası ({interest}): {exc}")
    status_note = f" ({gn_errors} aramada hata)" if gn_errors else ""
    source_statuses.append(f"- Google Haberler: {gn_count} madde{status_note}")
    log(f"Google Haberler: {gn_count} madde alındı")

    extra_sources = read_lines_file("kaynaklar.txt")
    if extra_sources:
        log("Ek RSS kaynakları okunuyor...")
        for feed_url in extra_sources:
            try:
                feed_bytes = fetch_bytes(feed_url)
                items = parse_rss_items(feed_bytes, feed_url, 10, date_tr)
                raw_items.extend(items)
                source_statuses.append(f"- {feed_url}: {len(items)} madde")
                log(f"{feed_url}: {len(items)} madde alındı")
            except Exception as exc:
                source_statuses.append(f"- {feed_url}: HATA ({exc})")
                log(f"Ek RSS hatası ({feed_url}): {exc}")
    else:
        source_statuses.append("- Ek RSS kaynakları: yok/boş")

    log("Önceki issue bağlantıları kontrol ediliyor...")
    seen_urls: set[str] = set()
    try:
        seen_urls = fetch_seen_urls(github_repo, github_token)
    except Exception as exc:
        log(f"Önceki issue okunamadı: {exc}")

    deduped: list[dict] = []
    batch_urls: set[str] = set()
    for item in raw_items:
        url = item["url"].strip()
        if not url or url in batch_urls or url in seen_urls:
            continue
        batch_urls.add(url)
        deduped.append(item)
        if len(deduped) >= 60:
            break

    log(f"Tekrar ayıklama sonrası {len(deduped)} madde kaldı.")
    status_block = "## Kaynak durumu\n" + "\n".join(source_statuses)
    issue_title = f"Günlük bülten - {date_tr}"

    if not deduped:
        body = f"Bugün yeni madde bulunamadı.\n\n{status_block}"
        issue_url = ""
        if github_repo and github_token:
            issue_url = create_github_issue(github_repo, github_token, github_owner, issue_title, body)
        if gmail_address and gmail_password:
            try:
                plain_mail = f"{body}\n\nIssue: {issue_url}" if issue_url else body
                html_mail = build_html_email(body, issue_url, issue_title)
                send_email(gmail_address, gmail_password, issue_title, plain_mail, html_mail)
            except Exception as exc:
                log(f"E-posta gönderilemedi: {exc}")
        return

    if not gemini_key:
        log("GEMINI_API_KEY eksik.")
        preview = "\n".join(f"- {it['title']} ({it['source']})" for it in deduped[:20])
        body = f"GEMINI_API_KEY tanımlı değil.\n\n{status_block}\n\n## Toplanan başlıklar\n{preview}"
        if github_repo and github_token:
            create_github_issue(github_repo, github_token, github_owner, "Gemini'ye ulaşılamadı", body)
        return

    compact_list = [
        {
            "numara": idx + 1,
            "baslik": it["title"],
            "kaynak": it["source"],
            "tarih": it["date"],
            "aciklama": it["summary"],
        }
        for idx, it in enumerate(deduped)
    ]

    selection_prompt = (
        "Aşağıdaki ilgi alanları ve numaralı haber/mevzuat listesini incele.\n"
        "Her ilgi alanı için en ilgili en fazla 3 madde seç (toplamda en fazla 10 madde).\n"
        "Listede olmayan numara uydurma.\n"
        "Yalnızca şu JSON formatında yanıt ver, başka açıklama yazma:\n"
        '[{"ilgi_alani": "...", "maddeler": [1, 2]}]\n\n'
        f"İlgi alanları:\n{json.dumps(interests, ensure_ascii=False)}\n\n"
        f"Maddeler:\n{json.dumps(compact_list, ensure_ascii=False)}"
    )

    log("Gemini seçim yapıyor...")
    used_models: list[str] = []
    try:
        selection_text, model_used = call_gemini_with_retry(gemini_key, gemini_model, gemini_fallback, selection_prompt)
        used_models.append(model_used)
        selections = extract_json_array(selection_text)
    except Exception as exc:
        log(f"Seçim aşamasında Gemini hatası: {exc}")
        preview = "\n".join(f"- {it['title']} ({it['source']})" for it in deduped[:20])
        body = (
            f"Hata: {exc}\n\n"
            f"{status_block}\n\n"
            f"## Toplanan başlıklar (en fazla 20)\n{preview}"
        )
        issue_url = ""
        if github_repo and github_token:
            issue_url = create_github_issue(github_repo, github_token, github_owner, "Gemini'ye ulaşılamadı", body)
        if gmail_address and gmail_password:
            try:
                plain_mail = f"{body}\n\nIssue: {issue_url}" if issue_url else body
                html_mail = build_html_email(body, issue_url, "Gemini'ye ulaşılamadı")
                send_email(gmail_address, gmail_password, "Gemini'ye ulaşılamadı", plain_mail, html_mail)
            except Exception as mail_exc:
                log(f"E-posta gönderilemedi: {mail_exc}")
        return

    time.sleep(5)

    selected_by_interest: list[tuple[str, list[dict]]] = []
    chosen_numbers: list[int] = []
    for entry in selections:
        if not isinstance(entry, dict):
            continue
        interest_name = str(entry.get("ilgi_alani") or "").strip() or "Genel"
        nums = entry.get("maddeler") or []
        chosen_items: list[dict] = []
        for n in nums:
            if isinstance(n, int) and 1 <= n <= len(deduped):
                if n not in chosen_numbers and len(chosen_numbers) < 10:
                    chosen_numbers.append(n)
                    chosen_items.append(deduped[n - 1])
                elif n in chosen_numbers:
                    chosen_items.append(deduped[n - 1])
        selected_by_interest.append((interest_name, chosen_items[:3]))

    if not chosen_numbers:
        log("Seçilen madde yok; 2. Gemini çağrısı atlanıyor.")
        body = f"Seçilen madde bulunamadı.\n\n{status_block}"
        if github_repo and github_token:
            create_github_issue(github_repo, github_token, github_owner, issue_title, body)
        return

    log("Seçilen maddelerin içerikleri getiriliyor...")
    content_map: dict[int, str] = {}
    for num in chosen_numbers:
        item = deduped[num - 1]
        try:
            raw_page = fetch_bytes(item["url"])
            page_text = html_to_text(decode_html(raw_page, item["url"]))[:1500]
            content_map[num] = page_text or item["summary"] or item["title"]
        except Exception as exc:
            log(f"Sayfa açılamadı ({item['url']}): {exc}")
            content_map[num] = f"{item['title']} - {item['summary']}".strip(" -")

    summary_payload = []
    for interest_name, items in selected_by_interest:
        mapped = []
        for it in items:
            num = deduped.index(it) + 1
            mapped.append(
                {
                    "baslik": it["title"],
                    "baglanti": it["url"],
                    "kaynak": it["source"],
                    "tarih": it["date"],
                    "icerik": content_map.get(num, it["summary"]),
                }
            )
        summary_payload.append({"ilgi_alani": interest_name, "maddeler": mapped})

    summary_prompt = (
        "Yalnızca verilen metinlere dayanarak Türkçe günlük bülten hazırla; bilgi uydurma.\n"
        "Başlıkları ve bağlantıları aynen koru. Yabancı dildeki haberleri Türkçe özetle.\n"
        "Biçim kuralları:\n"
        "- Her ilgi alanı için bir ara başlık kullan: ### İlgi Alanı\n"
        "- Her maddeyi şu biçimde yaz:\n"
        "  **[Başlık](bağlantı)** [Kaynak adı] · tarih\n"
        "  2-3 cümlelik Türkçe özet; son cümle bu maddenin neden önemli olduğunu açıklasın.\n"
        "- İçeriği olmayan ilgi alanı için tam olarak 'Bugün yeni bir şey yok.' yaz.\n\n"
        f"Veri:\n{json.dumps(summary_payload, ensure_ascii=False)}"
    )

    log("Gemini özet hazırlıyor...")
    try:
        bulletin_text, model_used = call_gemini_with_retry(gemini_key, gemini_model, gemini_fallback, summary_prompt)
        used_models.append(model_used)
    except Exception as exc:
        log(f"Özet aşamasında Gemini hatası: {exc}")
        preview = "\n".join(f"- {it['title']} ({it['source']})" for it in deduped[:20])
        body = (
            f"Hata: {exc}\n\n"
            f"{status_block}\n\n"
            f"## Toplanan başlıklar (en fazla 20)\n{preview}"
        )
        if github_repo and github_token:
            create_github_issue(github_repo, github_token, github_owner, "Gemini'ye ulaşılamadı", body)
        return

    model_info = ", ".join(dict.fromkeys(used_models))
    final_body = (
        f"{bulletin_text}\n\n"
        f"{status_block}\n"
        f"- Kullanılan Gemini modeli: {model_info}"
    )

    issue_url = ""
    if github_repo and github_token:
        log("GitHub issue açılıyor...")
        issue_url = create_github_issue(github_repo, github_token, github_owner, issue_title, final_body)
        log(f"Issue oluşturuldu: {issue_url}")

    if gmail_address and gmail_password:
        log("E-posta gönderiliyor...")
        try:
            plain_mail = f"{final_body}\n\nIssue: {issue_url}" if issue_url else final_body
            html_mail = build_html_email(final_body, issue_url, issue_title)
            send_email(gmail_address, gmail_password, issue_title, plain_mail, html_mail)
            log("E-posta gönderildi.")
        except Exception as exc:
            log(f"E-posta gönderilemedi: {exc}")
    else:
        log("Gmail ortam değişkenleri bulunamadı; e-posta atlandı.")


if __name__ == "__main__":
    main()
