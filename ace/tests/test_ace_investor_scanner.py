import unittest
from unittest.mock import patch

import yaml

from ace import ace_investor_scanner as scanner


# Extracted fields from NSE's VST Industries Regulation 31 filing for
# 30-Sep-2026. The exchange document uses a detail XBRL file and D_-prefixed
# name contexts paired with unprefixed numeric contexts.
NSE_VSTIND_XBRL = b"""<?xml version="1.0" encoding="UTF-8"?>
<xbrli:xbrl xmlns:xbrli="http://www.xbrl.org/2003/instance"
 xmlns:xbrldi="http://xbrl.org/2006/xbrldi"
 xmlns:in-bse-shp="http://www.bseindia.com/xbrl/shp/2025-10-31/in-bse-shp">
 <xbrli:context id="ShareholdingOfPromoterAndPromoterGroup_ContextI">
  <xbrli:entity><xbrli:segment>
   <xbrldi:explicitMember dimension="in-bse-shp:ShareholdingOfPromoterAndPromoterGroupAxis">in-bse-shp:ShareholdingOfPromoterAndPromoterGroupMember</xbrldi:explicitMember>
  </xbrli:segment></xbrli:entity>
 </xbrli:context>
 <xbrli:context id="PublicShareholding_ContextI">
  <xbrli:entity><xbrli:segment>
   <xbrldi:explicitMember dimension="in-bse-shp:PublicShareholdingAxis">in-bse-shp:PublicShareholdingMember</xbrldi:explicitMember>
  </xbrli:segment></xbrli:entity>
 </xbrli:context>
 <xbrli:context id="DetailsOfSharesHeldByResidentIndividualShareholdersHoldingNominalShareCapitalInExcessOfRsTwoLakh_Context15">
  <xbrli:entity><xbrli:identifier scheme="http://www.bseindia.com/in-bse-shp/ScripCode">509966</xbrli:identifier></xbrli:entity>
  <xbrli:period><xbrli:instant>2026-09-30</xbrli:instant></xbrli:period>
 </xbrli:context>
 <in-bse-shp:ShareholdingAsAPercentageOfTotalNumberOfShares contextRef="ShareholdingOfPromoterAndPromoterGroup_ContextI">0.3216</in-bse-shp:ShareholdingAsAPercentageOfTotalNumberOfShares>
 <in-bse-shp:ShareholdingAsAPercentageOfTotalNumberOfShares contextRef="PublicShareholding_ContextI">0.6784</in-bse-shp:ShareholdingAsAPercentageOfTotalNumberOfShares>
 <in-bse-shp:NameOfTheShareholder contextRef="D_DetailsOfSharesHeldByResidentIndividualShareholdersHoldingNominalShareCapitalInExcessOfRsTwoLakh_Context15">Radhakishan Shivkishan Damani</in-bse-shp:NameOfTheShareholder>
 <in-bse-shp:NameOfTheShareholder contextRef="D_PAC_Public15">Radhakishan S Damani</in-bse-shp:NameOfTheShareholder>
 <in-bse-shp:NumberOfShares contextRef="DetailsOfSharesHeldByResidentIndividualShareholdersHoldingNominalShareCapitalInExcessOfRsTwoLakh_Context15">5351850</in-bse-shp:NumberOfShares>
 <in-bse-shp:NumberOfShares contextRef="PAC_Public15">44078298</in-bse-shp:NumberOfShares>
 <in-bse-shp:ShareholdingAsAPercentageOfTotalNumberOfShares contextRef="DetailsOfSharesHeldByResidentIndividualShareholdersHoldingNominalShareCapitalInExcessOfRsTwoLakh_Context15">0.0315</in-bse-shp:ShareholdingAsAPercentageOfTotalNumberOfShares>
 <in-bse-shp:NameOfThePAC contextRef="D_PAC_Public15">Radhakishan S Damani</in-bse-shp:NameOfThePAC>
</xbrli:xbrl>
"""


# Named-holder row from BSE's Reliance Industries iXBRL filing for
# 31-Mar-2026. BSE returns inline-XBRL HTML with the same D_ context pattern.
BSE_RELIANCE_IXBRL = b"""<html xmlns="http://www.w3.org/1999/xhtml"
 xmlns:in-bse-shp="http://www.bseindia.com/xbrl/shp/2025-10-31/in-bse-shp"
 xmlns:xbrli="http://www.xbrl.org/2003/instance"
 xmlns:xbrldi="http://xbrl.org/2006/xbrldi">
 <xbrli:context id="ShareholdingOfPromoterAndPromoterGroup_ContextI">
  <xbrli:entity><xbrli:segment>
   <xbrldi:explicitMember dimension="in-bse-shp:ShareholdingOfPromoterAndPromoterGroupAxis">in-bse-shp:ShareholdingOfPromoterAndPromoterGroupMember</xbrldi:explicitMember>
  </xbrli:segment></xbrli:entity>
 </xbrli:context>
 <xbrli:context id="PublicShareholding_ContextI">
  <xbrli:entity><xbrli:segment>
   <xbrldi:explicitMember dimension="in-bse-shp:PublicShareholdingAxis">in-bse-shp:PublicShareholdingMember</xbrldi:explicitMember>
  </xbrli:segment></xbrli:entity>
 </xbrli:context>
 <xbrli:context id="IndividualsOrHUF_Context15">
  <xbrli:entity><xbrli:identifier scheme="http://www.bseindia.com/in-bse-shp/ScripCode">500325</xbrli:identifier></xbrli:entity>
  <xbrli:period><xbrli:instant>2026-03-31</xbrli:instant></xbrli:period>
 </xbrli:context>
 <ix:nonfraction name="in-bse-shp:ShareholdingAsAPercentageOfTotalNumberOfShares" contextref="ShareholdingOfPromoterAndPromoterGroup_ContextI">0.5000</ix:nonfraction>
 <ix:nonfraction name="in-bse-shp:ShareholdingAsAPercentageOfTotalNumberOfShares" contextref="PublicShareholding_ContextI">0.5000</ix:nonfraction>
 <ix:nonnumeric name="in-bse-shp:NameOfTheShareholder" contextref="D_IndividualsOrHUF_Context15">Mukesh D Ambani</ix:nonnumeric>
 <ix:nonnumeric name="in-bse-shp:NameOfTheShareholder" contextref="D_PAC_Public15">Radhakishan S Damani</ix:nonnumeric>
 <ix:nonfraction name="in-bse-shp:NumberOfShares" contextref="IndividualsOrHUF_Context15">16104040</ix:nonfraction>
 <ix:nonfraction name="in-bse-shp:NumberOfShares" contextref="PAC_Public15">44078298</ix:nonfraction>
 <ix:nonfraction name="in-bse-shp:ShareholdingAsAPercentageOfTotalNumberOfShares" contextref="IndividualsOrHUF_Context15">0.12</ix:nonfraction>
</html>
"""


class AceInvestorScannerTests(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        with scanner.CONFIG_FILE.open("r", encoding="utf-8") as source:
            cls.config = yaml.safe_load(source)
        cls.lookup = scanner.build_investor_lookup(cls.config)

    def test_nse_detail_extracts_known_vst_holding(self):
        rows = scanner.extract_xbrl_records(
            NSE_VSTIND_XBRL,
            "NSE",
        )

        self.assertEqual(len(rows), 1)
        self.assertEqual(
            rows[0]["shareholderName"],
            "Radhakishan Shivkishan Damani",
        )
        self.assertEqual(rows[0]["noOfShares"], 5351850.0)
        self.assertEqual(rows[0]["percentage"], 3.15)

        holding = scanner.extract_holding(
            rows[0],
            {
                "exchange": "NSE",
                "symbol": "VSTIND",
                "name": "VST Industries Limited",
                "isin": "INE710A01016",
                "scrip_code": "",
            },
            self.lookup,
            "https://nsearchives.nseindia.in/corporate/xbrl/SHP_fixture.xml",
        )

        self.assertEqual(holding["investor_id"], "radhakishan_damani")
        self.assertEqual(holding["shares"], 5351850.0)

    def test_nse_scanner_downloads_detail_instead_of_matching_index(self):
        index = [
            {
                "date": "30-JUN-2026",
                "broadcastDate": "09-JUL-2026 16:45:42",
                "recordId": "210711",
                "xbrl": "https://nsearchives.nseindia.in/older.xml",
                "name": "VST Industries Limited",
                "pr_and_prgrp": "32.16",
                "public_val": "67.84",
            },
            {
                "date": "30-SEP-2026",
                "broadcastDate": "07-OCT-2026 14:27:32",
                "recordId": "213377",
                "xbrl": "https://nsearchives.nseindia.in/latest.xml",
                "name": "VST Industries Limited",
                "pr_and_prgrp": "32.16",
                "public_val": "67.84",
            },
        ]

        with (
            patch.object(scanner, "request_json", return_value=index),
            patch.object(scanner, "request_bytes", return_value=NSE_VSTIND_XBRL),
            patch.object(
                scanner,
                "extract_records",
                side_effect=AssertionError("index rows are not holder details"),
            ),
        ):
            holdings, status = scanner.scan_nse_company(
                {
                    "exchange": "NSE",
                    "symbol": "VSTIND",
                    "name": "VST Industries Limited",
                    "isin": "INE710A01016",
                    "scrip_code": "",
                },
                self.config,
                self.lookup,
            )

        self.assertEqual(status["status"], "success")
        self.assertEqual(status["filing_period"], "2026-09-30")
        self.assertEqual(status["index_records"], 2)
        self.assertEqual(len(holdings), 1)
        self.assertEqual(holdings[0]["quarter"], "2026-09-30")
        self.assertEqual(holdings[0]["shares"], 5351850.0)

    def test_bse_inline_xbrl_extracts_named_holder(self):
        rows = scanner.extract_xbrl_records(
            BSE_RELIANCE_IXBRL,
            "BSE",
        )

        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["shareholderName"], "Mukesh D Ambani")
        self.assertEqual(rows[0]["noOfShares"], 16104040.0)

    def test_bse_scanner_uses_full_index_params_and_latest_detail(self):
        response = {
            "Table": [
                {
                    "EndDate": "2025-12-31T00:00:00",
                    "IsXBRL": 1,
                    "XBRLAttachment": "/XBRLFILES/older.html",
                },
                {
                    "EndDate": "2026-03-31T00:00:00",
                    "IsXBRL": 1,
                    "XBRLAttachment": "/XBRLFILES/latest.html",
                    "D": "2026-04-21T13:17:00",
                },
            ]
        }
        custom_lookup = {
            "mukesh d ambani": {
                "investor_id": "test_holder",
                "investor_name": "Mukesh D Ambani",
                "matched_name": "Mukesh D Ambani",
            }
        }

        with (
            patch.object(scanner, "request_json", return_value=response) as request,
            patch.object(
                scanner,
                "request_bytes",
                return_value=BSE_RELIANCE_IXBRL,
            ) as detail,
        ):
            holdings, status = scanner.scan_bse_company(
                {
                    "exchange": "BSE",
                    "symbol": "RELIANCE",
                    "name": "Reliance Industries Limited",
                    "isin": "INE002A01018",
                    "scrip_code": "500325",
                },
                self.config,
                custom_lookup,
            )

        self.assertEqual(status["status"], "success")
        self.assertEqual(status["filing_period"], "2026-03-31")
        self.assertEqual(holdings[0]["shares"], 16104040.0)
        self.assertEqual(holdings[0]["source"], "BSE")
        self.assertEqual(
            detail.call_args.args[0],
            "https://www.bseindia.com/XBRLFILES/latest.html",
        )
        self.assertEqual(
            request.call_args.kwargs["params"],
            {
                "scripcode": "500325",
                "flag": "0",
                "indtype": "",
            },
        )

    def test_empty_bse_index_table_means_no_filing(self):
        self.assertEqual(scanner._latest_bse_filing({"Table": []}), (None, 0))

    def test_bse_company_discovery_maps_official_scrip_fields(self):
        sample = [
            {
                "SCRIP_CD": "500002",
                "Scrip_Name": "ABB India Ltd",
                "Issuer_Name": "ABB India Limited",
                "Status": "Active",
                "GROUP": "A",
                "ISIN_NUMBER": "INE117A01022",
                "scrip_id": "ABB",
                "Segment": "Equity",
            },
            {
                "SCRIP_CD": "500999",
                "Scrip_Name": "Inactive Example",
                "Status": "Delisted",
                "scrip_id": "OLD",
                "Segment": "Equity",
            },
        ]

        with patch.object(scanner, "request_json", return_value=sample):
            companies = scanner.discover_bse_companies()

        self.assertEqual(
            companies,
            [{
                "exchange": "BSE",
                "symbol": "ABB",
                "scrip_code": "500002",
                "isin": "INE117A01022",
                "name": "ABB India Limited",
            }],
        )

    def test_period_ordering_uses_reporting_date_and_exchange_formats(self):
        june = {"quarter": "30-JUN-2026", "filing_date": "09-JUL-2026"}
        september = {
            "quarter": "2026-09-30",
            "filing_date": "07-OCT-2026 14:27:32",
        }

        self.assertGreater(
            scanner.period_rank(september),
            scanner.period_rank(june),
        )

    def test_older_late_arriving_filing_does_not_create_false_change(self):
        previous_latest = {
            "exchange": "NSE",
            "symbol": "VSTIND",
            "isin": "INE710A01016",
            "investor_id": "radhakishan_damani",
            "quarter": "2026-09-30",
            "shares": 5351850,
            "percentage": 3.15,
        }
        delayed_older = {
            **previous_latest,
            "quarter": "2026-06-30",
            "shares": 5000000,
            "percentage": 2.94,
        }

        with patch.object(scanner, "load_json", return_value=[]):
            events = scanner.detect_events(
                [delayed_older],
                [previous_latest],
                self.config,
            )

        self.assertEqual(events, [])

    def test_multiple_investor_report_uses_only_same_latest_quarter(self):
        old_a = {
            "isin": "INE002A01018",
            "symbol": "RELIANCE",
            "investor_id": "radhakishan_damani",
            "shareholder": "Radhakishan Damani",
            "quarter": "2026-06-30",
            "shares": 100,
        }
        old_b = {
            **old_a,
            "investor_id": "vijay_kedia",
            "shareholder": "Vijay Kedia",
            "shares": 200,
        }
        latest_a = {
            **old_a,
            "quarter": "2026-09-30",
            "shares": 150,
        }

        self.assertEqual(
            scanner.build_multiple_investor_report(
                [old_a, old_b, latest_a]
            ),
            [],
        )

    def test_multiple_investor_snapshot_is_visible_as_event(self):
        multiple = [{
            "isin": "INE002A01018",
            "symbol": "RELIANCE",
            "company": "Reliance Industries Limited",
            "quarter": "2026-09-30",
            "investor_count": 2,
            "investors": [
                {"investor": "Radhakishan Damani", "shares": 150},
                {"investor": "Vijay Kedia", "shares": 250},
            ],
        }]

        events = scanner.refresh_multiple_investor_events([], multiple)

        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["event_type"], "multiple_ace_investors")
        self.assertEqual(
            events[0]["investors"],
            ["Radhakishan Damani", "Vijay Kedia"],
        )
        self.assertEqual(events[0]["investor_count"], 2)


if __name__ == "__main__":
    unittest.main()
