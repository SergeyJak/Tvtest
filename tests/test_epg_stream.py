import gzip
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

from iptv_epg_stream import build_epg, normalize
from iptv_multi import channels_from_text


PLAYLIST = """#EXTM3U x-tvg-url="https://private.invalid/guide.xml.gz"
#EXTINF:-1,Россия 24 HD
https://example.invalid/stream1
#EXTINF:-1,Россия 24 SD
https://example.invalid/stream2
#EXTINF:-1,ТВ 3
https://example.invalid/stream3
"""


def guide(title="Новости", channel="russia24", count=1):
    programs = "".join(
        f'<programme channel="{channel}" start="20261122{i:06d} +0000" '
        f'stop="20261123{i:06d} +0000"><title>{title}</title></programme>'
        for i in range(count)
    )
    return (f'<?xml version="1.0" encoding="utf-8"?>\n'
            f'<tv><channel id="{channel}"><display-name>Россия 24</display-name></channel>'
            f'{programs}</tv>').encode()


class StreamingEpgTests(unittest.TestCase):
    def test_video_quality_variants_preserve_channel_identity(self):
        for suffix in ("HD 50", "HD50", "UHD 60 FPS", "1080p", "4K", "50fps"):
            self.assertEqual(normalize("РБК " + suffix), normalize("РБК"))
        self.assertEqual(normalize("Sky Sports News HD 50 UK"), normalize("Sky Sports News UK"))
        for left, right in (
            ("Россия 1 +2", "Россия 1 -2"),
            ("Россия 1 +2", "Россия 1 2"),
            ("Россия 1 +2 (Уфа)", "Россия 1 +2 (Омск)"),
            ("Sky Sports UK", "Sky Sports US"),
            ("Sky Sports 1", "Sky Sports 2"),
            ("Sport 50", "Sport"),
            ("Cinema HD Orig", "Cinema HD"),
            ("Disney+", "Disney"),
        ):
            self.assertNotEqual(normalize(left), normalize(right))

    def test_quality_variants_match_without_replacing_regional_or_offset_schedules(self):
        names = ["РБК HD 50", "Sky Sports News HD50 UK", "Sky Sports News HD50 US",
                 "Россия 1 +2 (Уфа)", "Россия 1 -2 (Уфа)", "Россия 1 +2 (Омск)",
                 "Cinema HD Orig", "Cinema HD"]
        playlist = "#EXTM3U\n" + "\n".join(
            f'#EXTINF:-1 tvg-id="private-{i}",{name}\nhttps://example.invalid/{i}'
            for i, name in enumerate(names))
        listings = [("rbc", "РБК", "Business news"),
                    ("sky", "Sky Sports News UK", "Sports UK"),
                    ("ufa", "Россия 1 +2 (Уфа)", "Ufa"),
                    ("cinema", "Cinema", "Film")]
        xml = "<tv>" + "".join(
            f'<channel id="{cid}"><display-name>{name}</display-name></channel>'
            for cid, name, title in listings) + "".join(
            f'<programme channel="{cid}" start="20261122080000 +0000" stop="20261122090000 +0000"><title>{title}</title></programme>'
            for cid, name, title in listings) + "</tv>"
        with tempfile.TemporaryDirectory() as folder:
            tmp = Path(folder)
            source, output = tmp / "guide.xml", tmp / "out.xml"
            source.write_text(xml, encoding="utf-8")
            report = build_epg(playlist, [str(source)], output)
            ids = [c.id for c in channels_from_text(playlist)]
            actual = {p.get("channel"): p.findtext("title") for p in ET.parse(output).findall("programme")}
            self.assertEqual(actual, {ids[0]:"Business news", ids[1]:"Sports UK",
                                      ids[3]:"Ufa", ids[7]:"Film"})
            self.assertEqual(report["channels_with_epg"], 4)

    def test_conflicting_display_aliases_without_exact_id_are_rejected(self):
        playlist = "#EXTM3U\n#EXTINF:-1,News East\nhttps://example.invalid/east\n#EXTINF:-1,News West\nhttps://example.invalid/west"
        xml = ('<tv><channel id="ambiguous"><display-name>News East</display-name>'
               '<display-name>News West</display-name></channel>'
               '<programme channel="ambiguous" start="20261122080000 +0000"><title>News</title></programme></tv>')
        with tempfile.TemporaryDirectory() as folder:
            tmp = Path(folder)
            source, output = tmp / "guide.xml", tmp / "out.xml"
            source.write_text(xml)
            with self.assertRaisesRegex(ValueError, "No matching XMLTV programmes"):
                build_epg(playlist, [str(source)], output)

    def test_gzip_and_priority_with_multiple_sources(self):
        with tempfile.TemporaryDirectory() as folder:
            tmp = Path(folder)
            (tmp / "first.gz").write_bytes(gzip.compress(guide()))
            (tmp / "second.xml").write_bytes(guide("Different"))
            output = tmp / "output.xml.gz"
            report = build_epg(PLAYLIST,
                               [str(tmp / "first.gz"), str(tmp / "second.xml")],
                               output)
            self.assertEqual(report["channels_total"], 3)
            self.assertEqual(report["channels_with_epg"], 2)
            self.assertEqual(report["programmes"], 2)
            root = ET.fromstring(gzip.decompress(output.read_bytes()))
            ids = [c.id for c in channels_from_text(PLAYLIST)]
            self.assertEqual([p.get("channel") for p in root.findall("programme")],
                             ids[:2])
            self.assertEqual({p.findtext("title") for p in root.findall("programme")},
                             {"Новости"})

    def test_identical_listing_enrichment_preserves_first_source_and_icons(self):
        with tempfile.TemporaryDirectory() as folder:
            tmp = Path(folder)
            first, second, output = tmp / "first.xml", tmp / "second.xml", tmp / "out.xml.gz"
            first.write_bytes(guide())
            second.write_bytes(guide().replace(
                b'</display-name>', b'</display-name><icon src="https://images.example/logo.png"/>'
            ).replace(b'</title>', '</title><desc lang="ru">Описание выпуска</desc>'.encode()))
            report = build_epg(PLAYLIST, [str(first), str(second)], output)
            self.assertEqual(report["programmes"], 2)
            self.assertEqual(report["descriptions_enriched"], 2)
            self.assertEqual(report["programmes_with_descriptions"], 2)
            self.assertEqual(report["channels_with_icons"], 2)
            root = ET.fromstring(gzip.decompress(output.read_bytes()))
            self.assertEqual([p.findtext("desc") for p in root.findall("programme")],
                             ["Описание выпуска"] * 2)
            self.assertEqual(root.find("channel/icon").get("src"), "https://images.example/logo.png")

    def test_description_never_overrides_original_or_conflicting_broadcast(self):
        with tempfile.TemporaryDirectory() as folder:
            tmp = Path(folder)
            first, second, output = tmp / "first.xml", tmp / "second.xml", tmp / "out.xml"
            original = guide()
            first.write_bytes(original)
            for competing in (guide("Different"), original.replace(b'20261123', b'20261124')):
                second.write_bytes(competing.replace(b'</title>', b'</title><desc>Wrong</desc>'))
                report = build_epg(PLAYLIST, [str(first), str(second)], output)
                self.assertEqual(report["descriptions_enriched"], 0)
                self.assertEqual(report["programmes_with_descriptions"], 0)
                self.assertIsNone(ET.parse(output).find("programme/desc"))
            first.write_bytes(original.replace(b'</title>', b'</title><desc>Original</desc>'))
            second.write_bytes(original.replace(b'</title>', b'</title><desc>Other</desc>'))
            report = build_epg(PLAYLIST, [str(first), str(second)], output)
            self.assertEqual(report["descriptions_enriched"], 0)
            self.assertEqual(ET.parse(output).findtext("programme/desc"), "Original")

    def test_fallback_duplicates_enrich_only_the_winning_priority(self):
        playlist = '#EXTM3U\n#EXTINF:-1 tvg-id="missing",Россия 24 HD\nhttps://example.invalid/stream'
        with tempfile.TemporaryDirectory() as folder:
            tmp = Path(folder)
            first, second, output = tmp / "first.xml", tmp / "second.xml", tmp / "out.xml"
            first.write_bytes(guide())
            second.write_bytes(guide().replace(b'</title>', b'</title><desc>Fallback detail</desc>'))
            report = build_epg(playlist, [str(first), str(second)], output)
            self.assertEqual(report["descriptions_enriched"], 1)
            self.assertEqual(report["programmes_with_descriptions"], 1)
            self.assertEqual(ET.parse(output).findtext("programme/desc"), "Fallback detail")
            exact = tmp / "exact.xml"
            exact.write_bytes(guide("Exact", channel="missing"))
            report = build_epg(playlist, [str(first), str(second), str(exact)], output)
            self.assertEqual(report["descriptions_enriched"], 0)
            self.assertEqual(ET.parse(output).findtext("programme/title"), "Exact")
            self.assertIsNone(ET.parse(output).find("programme/desc"))

    def test_unsafe_icons_are_not_exported(self):
        with tempfile.TemporaryDirectory() as folder:
            tmp = Path(folder)
            source, output = tmp / "source.xml", tmp / "out.xml"
            for url in ("https://images.example/logo.png?token=secret",
                        "https://user:secret@images.example/logo.png",
                        "http://images.example/logo.png"):
                source.write_bytes(guide().replace(b'</display-name>',
                    ('</display-name><icon src="' + url + '"/>').encode()))
                report = build_epg(PLAYLIST, [str(source)], output)
                self.assertEqual(report["channels_with_icons"], 0)
                self.assertIsNone(ET.parse(output).find("channel/icon"))

    def test_supplemental_preserves_schedule_and_enriches_equivalent_timezones(self):
        playlist = """#EXTM3U
#EXTINF:-1 tvg-id="primary",Россия 24 HD
https://example.invalid/a
#EXTINF:-1,ТВ 3
https://example.invalid/b
"""
        with tempfile.TemporaryDirectory() as folder:
            tmp = Path(folder)
            first, extra, output = tmp / "first.xml", tmp / "extra.xml", tmp / "out.xml"
            first.write_text('<tv><programme channel="primary" start="20261122080000 +0000" '
                             'stop="20261122090000 +0000"><title>Новости</title></programme></tv>')
            extra.write_text("""<tv><channel id="other"><display-name>Россия 24</display-name></channel>
<channel id="new"><display-name>ТВ 3</display-name></channel>
<programme channel="other" start="20261122100000 +0200" stop="20261122110000 +0200"><title>Новости</title><desc>Details</desc></programme>
<programme channel="other" start="20261122110000 +0200" stop="20261122120000 +0200"><title>Untrusted schedule</title></programme>
<programme channel="new" start="20261122080000 +0000" stop="20261122090000 +0000"><title>New channel</title></programme>
</tv>""")
            report = build_epg(playlist, [str(first)], output, supplemental_sources=[str(extra)])
            self.assertEqual(report["channels_with_epg"], 2)
            self.assertEqual(report["supplemental_channels_added"], 1)
            self.assertEqual(report["descriptions_enriched"], 1)
            self.assertEqual(report["supplemental_sources_failed"], 0)
            listings = ET.parse(output).findall("programme")
            self.assertEqual([p.findtext("title") for p in listings], ["Новости", "New channel"])
            self.assertEqual(listings[0].get("start"), "20261122080000 +0000")
            self.assertEqual(listings[0].findtext("desc"), "Details")

    def test_broken_supplemental_rolls_back_partial_updates(self):
        with tempfile.TemporaryDirectory() as folder:
            tmp = Path(folder)
            first, extra, output = tmp / "first.xml", tmp / "extra.xml", tmp / "out.xml"
            first.write_bytes(guide())
            extra.write_bytes(guide().replace(b'</title>', b'</title><desc>Discard me</desc>')[:-5])
            report = build_epg(PLAYLIST, [str(first)], output, supplemental_sources=[str(extra)])
            self.assertEqual(report["programmes"], 2)
            self.assertEqual(report["descriptions_enriched"], 0)
            self.assertEqual(report["programmes_with_descriptions"], 0)
            self.assertEqual(report["supplemental_sources_failed"], 1)
            self.assertIsNone(ET.parse(output).find("programme/desc"))

    def test_invalid_guide_never_overwrites_existing_output(self):
        with tempfile.TemporaryDirectory() as folder:
            tmp = Path(folder)
            output = tmp / "output.xml.gz"
            output.write_bytes(b"old-guide")
            (tmp / "invalid.xml").write_bytes(b"<tv><programme>")
            with self.assertRaises(ET.ParseError):
                build_epg(PLAYLIST, [str(tmp / "invalid.xml")], output)
            self.assertEqual(output.read_bytes(), b"old-guide")

    def test_unmatched_guide_never_overwrites_existing_output(self):
        with tempfile.TemporaryDirectory() as folder:
            tmp = Path(folder)
            output = tmp / "output.xml.gz"
            output.write_bytes(b"old-guide")
            (tmp / "unmatched.xml").write_bytes(
                b'<tv><programme channel="unknown" start="20260101000000 +0000">'
                b'<title>Other</title></programme></tv>'
            )
            with self.assertRaises(ValueError):
                build_epg(PLAYLIST, [str(tmp / "unmatched.xml")], output)
            self.assertEqual(output.read_bytes(), b"old-guide")

    def test_explicit_alias_maps_unrelated_channel_id(self):
        with tempfile.TemporaryDirectory() as folder:
            tmp = Path(folder)
            (tmp / "other.xml").write_bytes(guide(channel="provider.some-id"))
            out = tmp / "epg.xml"
            report = build_epg(PLAYLIST, [str(tmp / "other.xml")], out,
                               {"ТВ 3": "provider.some-id"})
            self.assertEqual(report["channels_with_epg"], 1)
            self.assertEqual(report["programmes"], 1)
            root = ET.parse(out).getroot()
            self.assertEqual(root.find("programme").get("channel"),
                             channels_from_text(PLAYLIST)[2].id)

    def test_provider_metadata_matches_without_changing_public_ids(self):
        playlist = """#EXTM3U
#EXTINF:-1 tvg-id="provider-42" group-title="Sport",Local sports label
https://example.invalid/stream1
#EXTINF:-1 group-title="News" tvg-name="Original News",Local news label
https://example.invalid/stream2
"""
        original = playlist.replace(' tvg-id="provider-42"', '').replace(' tvg-name="Original News"', '')
        channels = channels_from_text(playlist)
        self.assertEqual([c.id for c in channels], [c.id for c in channels_from_text(original)])
        self.assertEqual(channels[0].tvg_id, "provider-42")
        self.assertEqual(channels[1].tvg_name, "Original News")
        xml = b"""<tv>
<channel id="provider-42"><display-name>Different sports label</display-name></channel>
<channel id="news"><display-name>Original News</display-name></channel>
<programme channel="provider-42" start="20261122080000 +0000"><title>Sport</title></programme>
<programme channel="news" start="20261122080000 +0000"><title>News</title></programme>
</tv>"""
        with tempfile.TemporaryDirectory() as folder:
            tmp = Path(folder)
            source = tmp / "source.xml"
            source.write_bytes(xml)
            output = tmp / "output.xml"
            report = build_epg(playlist, [str(source)], output)
            self.assertEqual(report["channels_with_epg"], 2)
            self.assertEqual({p.get("channel"): p.findtext("title") for p in ET.parse(output).findall("programme")},
                             {channels[0].id: "Sport", channels[1].id: "News"})

    def test_exact_id_excludes_name_fallback_regardless_of_programme_order(self):
        playlist = """#EXTM3U
#EXTINF:-1 tvg-id="west" tvg-name="Local News",News West
https://example.invalid/west
"""
        declarations = """<channel id="east"><display-name>Local News</display-name></channel>
<channel id="west"><display-name>Unrelated name</display-name></channel>"""
        wrong = """<programme channel="east" start="20261128080000 +0000"><title>East</title></programme>
<programme channel="east" start="20261128090000 +0000"><title>East later</title></programme>"""
        exact = '<programme channel="west" start="20261128080000 +0000"><title>West</title></programme>'
        with tempfile.TemporaryDirectory() as folder:
            tmp = Path(folder)
            source = tmp / "guide.xml"
            backup = tmp / "backup.xml"
            output = tmp / "output.xml"
            for listing in ((wrong + exact,), (exact + wrong,), (wrong, exact), (exact, wrong)):
                with self.subTest(listing=listing):
                    sources = [source, backup][:len(listing)]
                    for file, programmes in zip(sources, listing):
                        file.write_text(f"<tv>{declarations}{programmes}</tv>")
                    report = build_epg(playlist, list(map(str, sources)), output)
                    self.assertEqual(report["programmes"], 1)
                    self.assertEqual([item.findtext("title") for item in ET.parse(output).findall("programme")],
                                     ["West"])

    def test_missing_provider_id_falls_back_to_playlist_name_before_tvg_name(self):
        playlist = """#EXTM3U
#EXTINF:-1 tvg-id="missing" tvg-name="Alternate",Playlist name
https://example.invalid/stream
"""
        with tempfile.TemporaryDirectory() as folder:
            tmp = Path(folder)
            source, output = tmp / "guide.xml", tmp / "output.xml"
            alternate = """<channel id="alt"><display-name>Alternate</display-name></channel>
<programme channel="alt" start="20261128080000 +0000"><title>Alternate listing</title></programme>"""
            source.write_text(f"<tv>{alternate}</tv>")
            build_epg(playlist, [str(source)], output)
            self.assertEqual(ET.parse(output).findtext("programme/title"), "Alternate listing")
            source.write_text(f"""<tv>
<channel id="regular"><display-name>Playlist name</display-name></channel>{alternate}
<programme channel="regular" start="20261128080000 +0000"><title>Playlist listing</title></programme>
</tv>""")
            build_epg(playlist, [str(source)], output)
            self.assertEqual([p.findtext("title") for p in ET.parse(output).findall("programme")],
                             ["Playlist listing"])

    def test_shared_provider_name_cannot_attach_a_regional_schedule_to_two_channels(self):
        playlist = """#EXTM3U
#EXTINF:-1 tvg-name="Local News",News East
https://example.invalid/east
#EXTINF:-1 tvg-name="Local News",News West
https://example.invalid/west
"""
        programme = '<programme channel="region" start="20261128080000 +0000"><title>West</title></programme>'
        with tempfile.TemporaryDirectory() as folder:
            tmp = Path(folder)
            source, output = tmp / "guide.xml", tmp / "output.xml"
            source.write_text(f"""<tv><channel id="region"><display-name>News West</display-name>
<display-name>Local News</display-name></channel>{programme}</tv>""")
            report = build_epg(playlist, [str(source)], output)
            self.assertEqual(report["channels_with_epg"], 1)
            self.assertEqual(ET.parse(output).find("programme").get("channel"),
                             channels_from_text(playlist)[1].id)
            source.write_text(f"""<tv><channel id="region"><display-name>Local News</display-name>
</channel>{programme}</tv>""")
            with self.assertRaisesRegex(ValueError, "No matching XMLTV programmes"):
                build_epg(playlist, [str(source)], output)

    def test_many_listings_do_not_require_full_feed_in_memory(self):
        with tempfile.TemporaryDirectory() as folder:
            tmp = Path(folder)
            source = tmp / "large.xml"
            source.write_bytes(guide(count=10000))
            output = tmp / "output.xml.gz"
            report = build_epg(PLAYLIST, [str(source)], output)
            self.assertEqual(report["scanned_programmes"], 10000)
            self.assertEqual(report["programmes"], 20000)


if __name__ == "__main__":
    unittest.main()
