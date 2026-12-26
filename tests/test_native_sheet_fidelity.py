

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
