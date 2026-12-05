"""Extract final answer declarations from Markdown, independently of their gold values."""

import re
import unicodedata

from bs4 import BeautifulSoup
from markdown_it import MarkdownIt

from .context_replay import fact_value


LABELS = {
    "采用值": "value",
    "最终采用值": "value",
    "最终值": "value",
    "有效值": "value",
    "适用范围": "scope",
    "统计范围": "scope",
    "未披露": "unknown",
    "未披露事项": "unknown",
    "尚未披露事项": "unknown",
}
DECLARATION = re.compile(
    r"^(?:[（(]?\d+[)）.、]\s*)?("
    + "|".join(sorted(LABELS, key=len, reverse=True))
    + r")\s*[:：]\s*(.+)$"
)
CITATION_NOTE = re.compile(
    r"^(?:按(?:照)?|依据|根据|见|来源|出处|引自|据|以该|(?:正式)?更正公告|首报和更正公告|\[来源\]|第\s*\d+\s*页)"
)
REVISION = re.compile(
    r"实际(?:为|应)|应为|改为|更正为|而非|并非|不是|不含|不包括|不适用|不得|另(?:含|计)|也(?:含|包括)"
)
NUMBER_UNIT = re.compile(r"\d+(?:\.\d+)?\s*(?:%|‰|[a-zA-Z\u4e00-\u9fff]+)")


def declarations(markdown, source):
    html = MarkdownIt("commonmark", {"html": False}).enable("table").render(markdown)
    soup = BeautifulSoup(html, "html.parser")
    for el in soup.select("pre,blockquote"):
        el.decompose()
    rows = []
    for link in soup.select("a[href]"):
        label = link.get_text(strip=True)
        if link.get("href") == source:
            tr = link.find_parent("tr")
            if tr:
                tr["data-current-source"] = "yes"
        if re.search(r"公告|首报|第\s*\d+\s*页|来源|更正|source|^\d+$", label, re.I):
            link.replace_with(" [来源] ")
        else:
            link.unwrap()
    for table in soup.select("table"):
        header = [el.get_text(strip=True) for el in table.select("thead th")]
        version_column = next(
            (
                i
                for i, label in enumerate(header)
                if label in {"公告版本", "版本", "公告", "状态", "采用状态"}
            ),
            None,
        )
        for tr in table.select("tbody tr"):
            cells = [td.get_text().strip() for td in tr.find_all("td", recursive=False)]
            if len(cells) >= 2 and cells[0].rstrip(":：") in LABELS:
                rows.append((LABELS[cells[0].rstrip(":：")], cells[1]))
            elif "value" in [LABELS.get(label) for label in header]:
                if version_column is not None and version_column < len(cells):
                    status = cells[version_column]
                    if re.search(
                        r"首报|旧版|已废弃|已被取代|不采用", status
                    ) and not tr.get("data-current-source"):
                        continue
                rows.extend(
                    (LABELS[k], value) for k, value in zip(header, cells) if k in LABELS
                )
        table.decompose()
    for br in soup.select("br"):
        br.replace_with("\n")
    for el in soup.select("p,li"):
        if el.name == "li" and el.find("p"):
            continue
        for line in el.get_text().splitlines():
            match = DECLARATION.match(line.strip())
            if match:
                rows.append((LABELS[match[1]], match[2]))
    return rows


def field_core(field, raw, settings):
    value = unicodedata.normalize("NFKC", raw).strip()
    year, metric = str(settings.get("year") or ""), settings.get("metric", "")

    def annotation(match):
        note = match[1].strip()
        if REVISION.search(note):
            return match[0]
        compact = re.sub(r"\s", "", note)
        if field == "value":
            before = re.sub(r"\s", "", value[: match.start()])
            unit = re.fullmatch(r"单位[:：](.+)", compact)
            if unit:
                suffix = {"百分比": "%", "百分号": "%"}.get(unit[1], unit[1])
                return (
                    ""
                    if re.fullmatch(r"[-+]?\d+(?:\.\d+)?" + re.escape(suffix), before)
                    else match[0]
                )
            label, *notes = re.split("[;,]", compact, maxsplit=1)
            if metric and label in {metric, year + "年" + metric}:
                if not notes or re.fullmatch(
                    r"(?:\[来源\][,，]?第\d+页|以(?:正式)?更正(?:公告)?为准)", notes[0]
                ):
                    return ""
        # References may contain dates or page numbers. An alternative amount
        # or a substantive qualifier in parentheses remains part of the answer.
        numeric_text = re.sub(r"\d+\s*[年月日页]", "", note)
        if CITATION_NOTE.match(note) and not NUMBER_UNIT.search(numeric_text):
            return ""
        return match[0]

    value = re.sub(r"\(([^()]*)\)", annotation, value).replace("[来源]", "")
    # Preserve a correction in the same labelled declaration, even after punctuation.
    clauses = re.split(r"[。；;]", value)
    if any(
        re.match(r"\s*(?:实际为|应为|改为|更正为|最终采用值?为)", s)
        for s in clauses[1:]
    ):
        return value.strip()
    return clauses[0].strip().rstrip(".").strip()


def canonical(field, raw, settings):
    value = field_core(field, raw, settings)
    year = str(settings.get("year") or "")
    if field == "value":
        value = fact_value("value_with_unit", value)
        metric = fact_value("metric", settings.get("metric", ""))
        # A count may be followed by the stated metric (e.g. '120 个已验收项目').
        if (
            metric
            and value.endswith(metric)
            and re.fullmatch(r"[-+]?\d+(?:\.\d+)?\D+", value[: -len(metric)])
        ):
            value = value[: -len(metric)]
        return value
    value = fact_value("scope" if field == "scope" else "undisclosed", value)
    if year:
        value = re.sub(re.escape(year) + r"年度", "本年度", value)
        if field == "unknown" and year.isdigit():
            value = re.sub(
                r"^(?:明年|次年|下一年|" + str(int(year) + 1) + r"年)", "次年", value
            )
            value = re.sub(r"^(?:下个季度|下一季度|下季度)", "下季度", value)
    if field == "scope":
        value = re.sub(
            r"[,，](?:沿用(?:首报|原有)的?统计范围|不代表全部[^,，。；;]*)(?:[,，]不(?:纳入|计入)临时台账)?$",
            "",
            value,
        )
        if year:
            prefix = rf"(?:{re.escape(year)}年(?:度)?(?:的)?)?(?:{re.escape(settings.get('metric', ''))})?"
            value = re.sub(
                "^" + prefix + r"(?:仅含|仅涵盖|只涵盖|仅统计|只统计|仅限于)", "", value
            )
        return value
    return re.sub(r"(?:在更正公告发布时)?(?:仍然|仍|尚)?未披露$", "", value)


def matches_final_fields(report, settings):
    rows = declarations(report, settings.get("source"))
    expected = {
        k: canonical(k, settings[k], settings) for k in ("value", "scope", "unknown")
    }
    observed = {}
    for field, raw in rows:
        value = canonical(field, raw, settings)
        if field in observed and observed[field] != value:
            return False, "contradictory_final_answers:" + field
        observed[field] = value
    for k, v in expected.items():
        if observed.get(k) != v:
            return False, (
                "missing_final_field:" if k not in observed else "final_field_mismatch:"
            ) + k
    return True, "outputs.final_report"
