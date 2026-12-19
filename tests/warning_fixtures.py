"""Synthetic NSWWS documents shared by the tests and the smoke script."""

from __future__ import annotations


def warning_document():
    return {
        "type": "FeatureCollection",
        "features": [
            {
                "type": "Feature",
                "geometry": {
                    "type": "MultiPolygon",
                    "coordinates": [[[
                        [-1, 51], [1, 51], [1, 52], [-1, 52], [-1, 51]
                    ]]],
                },
                "properties": {
                    "warningStatus": "ISSUED",
                    "warningLevel": "YELLOW",
                    "weatherType": ["RAIN"],
                    "warningHeadline": "Heavy rain may cause disruption",
                    "validFromDate": "2026-09-09T12:00:00Z",
                    "validToDate": "2026-09-09T20:00:00Z",
                    "warningFurtherDetails": "Persistent rain is expected.",
                    "whatToExpect": ["Some surface water."],
                    "whatShouldIDo": "Take care when travelling.",
                },
            }
        ],
    }


def feed_with(href: str) -> str:
    """Return an Atom feed whose related link is `href`."""
    return f'''<?xml version="1.0"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <link rel="related" href="{href}" />
</feed>'''
