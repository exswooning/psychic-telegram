"""Put back what an Office round trip loses on a native copy (download_upload: a read-only source).

Measured on a. -> b. (P3.7 run 1, 21 Nov 2026), the export/import changed, in every Doc, each paragraph's
`spacingMode` (COLLAPSE_LISTS dropped) and the header margin; in Sheets, the time zone (the importer's) and the
grid size (a 20,000 x 120 sheet came back 1,000 x 26, values intact). Each is writable on the target through
the app's own API, so one batchUpdate per file makes it identical. Reads the source only; writes the target only.

A Sheet's default top/bottom cell padding cannot be set back as a default (the import sets it, the API ignores it),
so it is repeated over each sheet; the default font's spelling ("arial,sans,sans-serif" -> "Arial")
is the same font (operator, 21 Nov 2026: font does not matter).
"""
from __future__ import annotations

import logging

from native_repair import without_form_tabs

log = logging.getLogger("native_styles")

DOC_STYLE_KEYS = ("marginHeader", "marginFooter", "marginTop", "marginBottom", "marginLeft", "marginRight")


def doc_requests(source: dict, target: dict) -> list:
    reqs = []
    for st, tt in zip(source.get("tabs") or [], target.get("tabs") or []):
        tab = (tt.get("tabProperties") or {}).get("tabId")
        sd, td = st.get("documentTab") or {}, tt.get("documentTab") or {}
        ss, ts = sd.get("documentStyle") or {}, td.get("documentStyle") or {}
        keys = [k for k in DOC_STYLE_KEYS if k in ss and ss[k] != ts.get(k)]
        if keys:
            reqs.append({"updateDocumentStyle": {"tabId": tab, "documentStyle": {k: ss[k] for k in keys},
                                                 "fields": ",".join(keys)}})
        sc, tc = (sd.get("body") or {}).get("content") or [], (td.get("body") or {}).get("content") or []
        reqs += _content_requests(sc, tc, tab, _named(sd), _named(td))
    return reqs


CELL_STYLE = ("paddingTop", "paddingBottom", "paddingLeft", "paddingRight", "contentAlignment")


def _named(doc: dict) -> dict:
    return {s.get("namedStyleType"): s.get("paragraphStyle") or {}
            for s in (doc.get("namedStyles") or {}).get("styles") or []}


def _size(v):
    """A dimension by its value: Google leaves a 0 magnitude out."""
    return (v.get("magnitude", 0), v.get("unit", "PT")) if isinstance(v, dict) else v


def _spacing_mode(paragraph: dict, named: dict):
    """What a paragraph shows: its own spacing mode, else its named style's, else Normal text's.

    Never spaceAbove/spaceBelow: the export carries what Google draws, and the API can report another value (a heading
    drawn at its style's 20 pt read 24), so writing the reported one moved 7 headings that were right (lesson 213)."""
    own = paragraph.get("paragraphStyle") or {}
    levels = (own, named.get(own.get("namedStyleType")) or {}, named.get("NORMAL_TEXT") or {})
    return next((lv["spacingMode"] for lv in levels if lv.get("spacingMode")), None)


def _content_requests(sc: list, tc: list, tab, sn: dict, tn: dict) -> list:
    """Paragraph spacing modes, and a table's row heights and cell padding, inside its cells too. A catch-up's re-import of
    infinexcreation.com's "Quotation Format" lost them: every row 10 pt shorter, two lines on the wrong page
    (30 Dec 2026, lesson 213). Styles only, so no index moves."""
    if len(sc) != len(tc):
        return []           # structure differs: pairing paragraphs by position would style the wrong ones
    reqs = []
    for sp, tp in zip(sc, tc):
        if "paragraph" in sp and "paragraph" in tp:
            want = _spacing_mode(sp["paragraph"], sn)
            if want and want != _spacing_mode(tp["paragraph"], tn):
                reqs.append({"updateParagraphStyle": {
                    "range": {"startIndex": tp["startIndex"], "endIndex": tp["endIndex"], "tabId": tab},
                    "paragraphStyle": {"spacingMode": want}, "fields": "spacingMode"}})
        elif "table" in sp and "table" in tp:
            srows, trows = (x["table"].get("tableRows") or [] for x in (sp, tp))
            if [len(r.get("tableCells") or []) for r in srows] != [len(r.get("tableCells") or []) for r in trows]:
                continue
            start, covered = {"index": tp["startIndex"], "tabId": tab}, set()
            for r, (sr, tr) in enumerate(zip(srows, trows)):
                high, low = ((x.get("tableRowStyle") or {}).get("minRowHeight") for x in (sr, tr))
                if high and _size(high) != _size(low or {}):
                    reqs.append({"updateTableRowStyle": {
                        "tableStartLocation": start, "rowIndices": [r],
                        "tableRowStyle": {"minRowHeight": high}, "fields": "minRowHeight"}})
                for c, (scell, tcell) in enumerate(zip(sr.get("tableCells") or [], tr.get("tableCells") or [])):
                    ss, ts = scell.get("tableCellStyle") or {}, tcell.get("tableCellStyle") or {}
                    style = {k: ss[k] for k in CELL_STYLE if ss.get(k) and _size(ss[k]) != _size(ts.get(k))}
                    high, wide = ts.get("rowSpan") or 1, ts.get("columnSpan") or 1
                    if style and (r, c) not in covered:       # a merged cell is styled whole, not the cells under it
                        reqs.append({"updateTableCellStyle": {
                            "tableRange": {"tableCellLocation": {"tableStartLocation": start, "rowIndex": r,
                                                                 "columnIndex": c}, "rowSpan": high, "columnSpan": wide},
                            "tableCellStyle": style, "fields": ",".join(style)}})
                    covered |= {(r + i, c + j) for i in range(high) for j in range(wide)}
                    reqs += _content_requests(scell.get("content") or [], tcell.get("content") or [], tab, sn, tn)
    return reqs


_SPAN = ("startRowIndex", "endRowIndex", "startColumnIndex", "endColumnIndex")


def _merge_requests(ss: dict, ts: dict) -> list:
    """The import cuts a merge to the columns that hold data (infinexcreation.com's "Sales Sheet": A1:X1 came back
    A1:F1 after a catch-up's re-import, 27 Dec 2026, lesson 149): unmerge what only the target has, then merge what
    only the source has. Ranges compared without their sheet's id, which the import renumbers."""
    def span(m):
        return tuple(m.get(k, 0 if k.startswith("start") else None) for k in _SPAN)
    src = {span(m) for m in ss.get("merges") or []}
    tgt = {span(m) for m in ts.get("merges") or []}
    gid = ts["properties"].get("sheetId", 0)

    def grid(s):
        return {"sheetId": gid, **{k: v for k, v in zip(_SPAN, s) if v is not None}}
    return ([{"unmergeCells": {"range": grid(s)}} for s in sorted(tgt - src, key=str)]
            + [{"mergeCells": {"range": grid(s), "mergeType": "MERGE_ALL"}} for s in sorted(src - tgt, key=str)])


def sheet_requests(source: dict, target: dict) -> list:
    reqs = []
    sp, tp = source.get("properties") or {}, target.get("properties") or {}
    if sp.get("timeZone") and sp["timeZone"] != tp.get("timeZone"):
        reqs.append({"updateSpreadsheetProperties": {"properties": {"timeZone": sp["timeZone"]}, "fields": "timeZone"}})
    # Tabs are paired by position. The tab Google adds in front when a copied Form is relinked took the first tab's
    # place, so a tab's size could be set on another one, and fewer rows than it holds deletes the rest. The padding
    # was written again at every check too (infinexcreation.com, lesson 215).
    target = without_form_tabs(source, target)
    if len(source.get("sheets") or []) != len(target.get("sheets") or []):
        return reqs
    for ss, ts in zip(source.get("sheets") or [], target.get("sheets") or []):
        sg = (ss.get("properties") or {}).get("gridProperties") or {}
        tg = (ts.get("properties") or {}).get("gridProperties") or {}
        keys = [k for k in ("rowCount", "columnCount") if sg.get(k) and sg[k] != tg.get(k)]
        # The import can freeze rows the source does not (the API leaves a 0 out): infinexcreation.com, lesson 149.
        keys += [k for k in ("frozenRowCount", "frozenColumnCount") if sg.get(k, 0) != tg.get(k, 0)]
        if keys:
            reqs.append({"updateSheetProperties": {
                "properties": {"sheetId": ts["properties"]["sheetId"], "gridProperties": {k: sg.get(k, 0) for k in keys}},
                "fields": ",".join("gridProperties." + k for k in keys)}})
        reqs += _merge_requests(ss, ts)          # after the grid: a merge may reach past the columns the import kept
    return reqs + padding_requests(source, target)


def padding_requests(source: dict, target: dict) -> list:
    """The import drops the spreadsheet's default top/bottom padding (2 -> 0: every cell's text sits ~2 px lower,
    measured on rendered PDFs) and the API will not take it back as a default, so the source's padding is
    repeated over each sheet. Whole sheets, so nothing is read to find where the data is: reading every cell
    of a 20,000 x 120 sheet on both sides, in several shards at once, swapped out 5 GB and the memory watchdog
    paused P3.7 run 6 (21 Nov 2026). The check folds a format equal to the default away (native_repair).
    Also after the cell repair's rewrite, which clears it with every other cell format (lesson 151)."""
    # ponytail: whole sheets also overwrite a cell's own padding; the Sheets UI cannot set one, and the check names any.
    # A table's cells then stand 3 px from the side, not its 8 (measured 30 Dec 2026): leave its range out, here and in
    # the check, if anyone minds.
    pad = ((source.get("properties") or {}).get("defaultFormat") or {}).get("padding")
    if not pad or pad == ((target.get("properties") or {}).get("defaultFormat") or {}).get("padding"):
        return []
    return [{"repeatCell": {"range": {"sheetId": ts["properties"].get("sheetId", 0)},      # Google leaves a 0 out
                            "cell": {"userEnteredFormat": {"padding": pad}},
                            "fields": "userEnteredFormat.padding"}}
            for ts in target.get("sheets") or [] if ts["properties"].get("sheetType", "GRID") == "GRID"]


# Only what doc_requests reads: a full get of a Doc past the 10 MB export limit held 4 GB in one shard and
# the memory watchdog drained P3.7 run 10 (22 Nov 2026).
_PARA = "startIndex,endIndex,paragraph(paragraphStyle(namedStyleType,spacingMode))"
DOC_FIELDS = ("tabs(tabProperties(tabId),documentTab(documentStyle,"
              "namedStyles(styles(namedStyleType,paragraphStyle(spacingMode))),"
              f"body(content({_PARA},table(tableRows(tableRowStyle(minRowHeight),tableCells("
              "tableCellStyle(rowSpan,columnSpan,paddingTop,paddingBottom,paddingLeft,paddingRight,contentAlignment),"
              f"content({_PARA}))))))))")
SHEET_FIELDS = "properties(timeZone,defaultFormat(padding)),sheets(properties(sheetId,title,gridProperties),merges)"


def realign(kind: str, src_api, tgt_api, sid: str, tid: str, execute=lambda fn: fn()) -> int:
    """Requests applied to the target (0: nothing to do, or a kind with nothing measured to put back)."""
    if kind == "docs":
        get = lambda api, i: execute(lambda: api.documents().get(documentId=i, includeTabsContent=True, fields=DOC_FIELDS).execute())  # noqa: E731
        reqs = doc_requests(get(src_api, sid), get(tgt_api, tid))
        # Tables on their own: one batch is all or nothing, and a table Google will not style must not cost the rest.
        is_table = lambda r: "updateTableRowStyle" in r or "updateTableCellStyle" in r  # noqa: E731
        tables, reqs = [r for r in reqs if is_table(r)], [r for r in reqs if not is_table(r)]
        if reqs:
            execute(lambda: tgt_api.documents().batchUpdate(documentId=tid, body={"requests": reqs}).execute())
        if tables:
            try:
                execute(lambda: tgt_api.documents().batchUpdate(documentId=tid, body={"requests": tables}).execute())
                reqs = reqs + tables
            except Exception as exc:      # noqa: BLE001 - the check names what is still different
                log.warning("tables of %s not restyled: %s", tid, str(exc)[:200])
    elif kind == "sheets":
        get = lambda api, i: execute(lambda: api.spreadsheets().get(spreadsheetId=i, fields=SHEET_FIELDS).execute())  # noqa: E731
        reqs = sheet_requests(get(src_api, sid), get(tgt_api, tid))
        if reqs:
            execute(lambda: tgt_api.spreadsheets().batchUpdate(spreadsheetId=tid, body={"requests": reqs}).execute())
    else:
        return 0
    return len(reqs)
