

def test_a_banded_ranges_text_reference_is_an_id_not_content():
    """infinexcreation.com, 26 Dec 2026: Google's bandedRangeReference (the bandedRangeId as text) differs on every
    copy, so a copied Sheet with banded rows read "bandedRangeReference: differ" (lesson 117)."""
    from native_repair import canonical_sheet

    def doc(band):
        return {"sheets": [{"properties": {"sheetId": 7, "title": "Form Responses 1"},
                            "bandedRanges": [{"bandedRangeId": band, "bandedRangeReference": str(band),
                                              "range": {"sheetId": 7, "startRowIndex": 0, "endRowIndex": 2}}]}]}
    assert canonical_sheet(doc(1041497175)) == canonical_sheet(doc(1585015738))
    other = doc(1585015738)
    other["sheets"][0]["bandedRanges"][0]["range"]["endRowIndex"] = 1
    assert canonical_sheet(doc(1041497175)) != canonical_sheet(other)        # a real difference still shows



def test_a_filter_views_id_is_an_id_not_content():
    """Lesson 120: filter views are fetched for the comparison, and their filterViewId was compared raw, like
    bandedRangeReference before it (lesson 117): a copy numbering them anew read "differs"."""
    from native_repair import canonical_sheet

    def doc(view):
        return {"sheets": [{"properties": {"sheetId": 7, "title": "Data"},
                            "filterViews": [{"filterViewId": view, "title": "Open items",
                                             "range": {"sheetId": 7, "startRowIndex": 0, "endRowIndex": 9}}]}]}
    assert canonical_sheet(doc(111)) == canonical_sheet(doc(222))
    other = doc(222)
    other["sheets"][0]["filterViews"][0]["title"] = "Closed items"
    assert canonical_sheet(doc(111)) != canonical_sheet(other)        # a real difference still shows
