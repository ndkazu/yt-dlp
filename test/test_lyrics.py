#!/usr/bin/env python3

# Allow direct execution
import os
import sys
import unittest
import unittest.mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import json
import tempfile

from yt_dlp import YoutubeDL, parse_options
from yt_dlp.postprocessor import LyricsPP
from yt_dlp.utils import PostProcessingError

SYNCED = '[ar:Somebody]\n[00:01.50]First line\n[00:04.00]\n[01:02.25]Second line'


def entry(**kwargs):
    return {
        'id': 1, 'trackName': 'My Song', 'artistName': 'Some Band', 'duration': 100, 'instrumental': False,
        'syncedLyrics': SYNCED, 'plainLyrics': 'First line\n\n\nSecond line', **kwargs}


class OfflineLyricsPP(LyricsPP):
    """answers: {part of the URL: text, or an exception}"""

    def __init__(self, ydl, answers, **kwargs):
        super().__init__(ydl, **kwargs)
        self.answers, self.asked = answers, []

    def _get_text(self, url, headers=None):
        self.asked.append(url)
        answer = next((v for k, v in self.answers.items() if k in url), None)
        if isinstance(answer, Exception):
            raise answer
        return answer


class TestLyricsNames(unittest.TestCase):
    def test_clean(self):
        for name, expected in {
            'My Song (Official Video)': 'My Song',
            'My Song [Clip officiel]': 'My Song',
            'My Song (Lyrics) SUBTITLES': 'My Song',
            'My Song (Part 2)': 'My Song (Part 2)',
            'My Song #love #2024': 'My Song',
            'My Song | Some Label': 'My Song',
            'Video Games': 'Video Games',
            'Audio': 'Audio',
        }.items():
            self.assertEqual(LyricsPP.clean(name), expected, name)

    def test_guess_songs(self):
        guess = LyricsPP.guess_songs
        self.assertEqual(guess({'track': 'T', 'artists': ['A', 'B'], 'title': 'x'})[:2], [('A, B', 'T'), ('A', 'T')])
        songs = guess({'title': 'Some Band, Guest - My Song (Clip officiel)'})
        self.assertEqual(songs, [('Some Band, Guest', 'My Song'), ('Some Band', 'My Song'), ('My Song', 'Some Band, Guest')])
        self.assertEqual(guess({'title': 'My Song', 'channel': 'Some Band - Topic'}), [('Some Band', 'My Song')])
        self.assertEqual(guess({'title': 'My Song', 'channel': 'SomeBandVEVO'}), [('SomeBand', 'My Song')])
        self.assertEqual(guess({}), [])

    def test_similarity(self):
        self.assertEqual(LyricsPP.similarity("L'Été", 'l’ete'), 1)
        self.assertGreater(LyricsPP.similarity('Some Band', 'Some Band & Guest'), 0.8)
        self.assertLess(LyricsPP.similarity('My Song', 'Another Tune'), 0.8)
        self.assertEqual(LyricsPP.similarity('', ''), 0)


class TestLyricsFormats(unittest.TestCase):
    def test_lrc(self):
        self.assertEqual(LyricsPP.parse_lrc(SYNCED), [(1.5, 'First line'), (62.25, 'Second line')])
        self.assertEqual(
            LyricsPP.parse_lrc('[00:09.00][00:03.00]Again\n[00:05.00]<00:05.00>By <00:06.00>word'),
            [(3, 'Again'), (5, 'By word'), (9, 'Again')])

    def test_vtt(self):
        vtt = (
            'WEBVTT\nKind: captions\n\n1\n00:00:01.500 --> 00:00:03.000 align:start\n♪ First <i>line</i>\nof two ♪\n\n'
            '00:04.000 --> 00:05.000\n[Music]\n\n01:00:02.250 --> 01:00:03.000\nYou &amp; me\n')
        expected = [(1.5, 'First line of two'), (3602.25, 'You & me')]
        self.assertEqual(LyricsPP.parse_vtt(vtt), expected)
        self.assertEqual(LyricsPP.parse_vtt(vtt.replace('\n', '\r\n')), expected)

    def test_text(self):
        self.assertEqual(LyricsPP.to_text([(1.5, 'a'), (62.25, 'b'), (59.999, 'c')]), '[00:01.50]a\n[01:02.25]b\n[01:00.00]c\n')
        self.assertEqual(LyricsPP.to_text(LyricsPP.plain_lines('\na\n\n\n b \n')), 'a\n\nb\n')


class TestLyrics(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name

    def run_pp(self, answers, info=None, params=None, **kwargs):
        ydl = YoutubeDL({'quiet': True, 'outtmpl': os.path.join(self.dir, '%(title)s.%(ext)s'), **(params or {})})
        self.addCleanup(ydl.close)
        warnings = []
        ydl.report_warning = lambda msg, *a, **k: warnings.append(msg)
        pp = OfflineLyricsPP(ydl, answers, **kwargs)
        _, result = pp.run({'id': 'x', 'ext': 'webm', 'title': 'Some Band - My Song', 'duration': 101, **(info or {})})
        return pp, result, warnings

    def files(self):
        content = {}
        for name in os.listdir(self.dir):
            with open(os.path.join(self.dir, name), encoding='utf-8') as f:
                content[name] = f.read()
        return content

    @staticmethod
    def json(*entries):
        return json.dumps(entries)

    def test_timed(self):
        _, info, _ = self.run_pp({'lrclib.net': self.json(entry())})
        self.assertEqual(self.files(), {'Some Band - My Song.lrc': '[00:01.50]First line\n[01:02.25]Second line\n'})
        self.assertEqual(info['lyrics_filepath'], os.path.join(self.dir, 'Some Band - My Song.lrc'))
        self.assertEqual(info['lyrics_source'], 'lrclib.net #1')
        self.assertEqual(info['lyrics_song'], {'artist': 'Some Band', 'track': 'My Song'})

    def test_title_before_artist(self):
        class Swapped(OfflineLyricsPP):
            def _get_text(self, url, headers=None):
                return super()._get_text(url) if 'artist_name=Some+Band' in url else '[]'

        ydl = YoutubeDL({'quiet': True, 'outtmpl': os.path.join(self.dir, '%(title)s.%(ext)s')})
        self.addCleanup(ydl.close)
        _, info = Swapped(ydl, {'lrclib.net': self.json(entry())}).run(
            {'id': 'x', 'ext': 'webm', 'title': 'My Song - Some Band', 'duration': 100})
        self.assertEqual(info['lyrics_song'], {'artist': 'Some Band', 'track': 'My Song'})

    def test_incomplete(self):
        _, info, _ = self.run_pp({'lrclib.net': PostProcessingError('down')})
        self.assertTrue(info['lyrics_incomplete'])
        self.assertNotIn('lyrics_incomplete', self.run_pp({})[1])

    def test_nearest_recording(self):
        self.run_pp({'lrclib.net': self.json(
            entry(duration=103.5, syncedLyrics='[00:01.00]far'), entry(duration=101, syncedLyrics='[00:01.00]near'))})
        self.assertEqual(self.files(), {'Some Band - My Song.lrc': '[00:01.00]near\n'})

    def test_other_length_drops_times(self):
        self.run_pp({'lrclib.net': self.json(entry(duration=140))}, platforms=['lrclib'])
        self.assertEqual(self.files(), {'Some Band - My Song.txt': 'First line\n\nSecond line\n'})

    def test_other_song_is_refused(self):
        self.run_pp({'lrclib.net': self.json(entry(artistName='Nobody Known'), entry(trackName='Different'), entry(instrumental=True))})
        self.assertEqual(self.files(), {})

    def test_captions(self):
        vtt = 'WEBVTT\n\n00:01.000 --> 00:02.000\nSung\n'
        subs = {'subtitles': {
            'en': [{'ext': 'vtt', 'data': vtt.replace('Sung', 'Translated')}], 'fr': [{'ext': 'vtt', 'data': vtt}]}}
        # Two languages and no known language of the song: do not guess
        self.run_pp({}, subs, platforms=['captions'])
        self.assertEqual(self.files(), {})
        self.run_pp({}, {**subs, 'language': 'fr-FR'}, platforms=['captions'])
        self.assertEqual(self.files(), {'Some Band - My Song.lrc': '[00:01.00]Sung\n'})

    def test_timed_wins_over_order(self):
        answers = {'lyrics.ovh': '{"lyrics": "Paroles de la chanson My Song par Some Band\\nWords"}', 'lrclib.net': self.json(entry())}
        pp, *_ = self.run_pp(answers, platforms=['ovh', 'lrclib'])
        self.assertIn('lyrics.ovh', pp.asked[0])
        self.assertEqual(list(self.files()), ['Some Band - My Song.lrc'])

    def test_only_given_platforms(self):
        answers = {'lyrics.ovh': '{"lyrics": "Paroles de la chanson My Song par Some Band\\nWords"}', 'lrclib.net': self.json(entry())}
        pp, *_ = self.run_pp(answers, platforms=['ovh'])
        self.assertTrue(all('lyrics.ovh' in url for url in pp.asked))
        self.assertEqual(self.files(), {'Some Band - My Song.txt': 'Words\n'})

    def test_failing_platform_does_not_stop(self):
        for failure in (PostProcessingError('down'), '<html>not JSON'):
            _, _, warnings = self.run_pp({'lrclib.net': failure, 'lyrics.ovh': '{"lyrics": "Words"}'}, params={'overwrites': True})
            self.assertEqual(len(warnings), 1)
            self.assertEqual(self.files(), {'Some Band - My Song.txt': 'Words\n'})

    def test_given_song(self):
        info = {'title': 'My Song Some Band Kinetic Typography', 'channel': 'somebody', 'duration': 100}
        answers = {'track_name=My+Song&artist_name=Some+Band': json.dumps([entry()])}
        self.assertNotIn('lyrics_source', self.run_pp(answers, info)[1])
        pp, found, *_ = self.run_pp(answers, info, song=('Some Band & Guest', 'My Song'))
        self.assertEqual(found['lyrics_source'], 'lrclib.net #1')
        self.assertIn('artist_name=Some+Band+%26+Guest', pp.asked[0])
        self.assertEqual(parse_options(['--write-lyrics', '--lyrics-song', '-A-', 'B', 'URL']).options.lyrics_song, ('-A-', 'B'))

    def test_search_link(self):
        for answers, expected in (({}, 1), ({'lyrics.ovh': '{"lyrics": "Words"}'}, 0)):
            shown = []
            with unittest.mock.patch.object(OfflineLyricsPP, 'to_screen', lambda self, text, *a, **k: shown.append(text)):
                pp, *_ = self.run_pp(answers, {'title': "L'Été & Co - Où (Clip officiel)"})
            links = [x for x in shown if 'https://genius.com/search?q=L%27%C3%89t%C3%A9+%26+Co+O%C3%B9' in x]
            self.assertEqual(len(links), expected)
            self.assertFalse([url for url in pp.asked if 'genius' in url])
        self.assertIsNone(LyricsPP.search_link({}))

    def test_existing_lyrics(self):
        with open(os.path.join(self.dir, 'Some Band - My Song.txt'), 'w', encoding='utf-8') as f:
            f.write('mine')
        pp, *_ = self.run_pp({'lrclib.net': self.json(entry())})
        self.assertEqual((pp.asked, self.files()), ([], {'Some Band - My Song.txt': 'mine'}))
        self.run_pp({'lrclib.net': self.json(entry())}, params={'overwrites': True})
        self.assertEqual(list(self.files()), ['Some Band - My Song.lrc'])

    def test_options(self):
        def lyrics(*args):
            pps = parse_options(['--ignore-config', *args]).ydl_opts['postprocessors']
            return next((pp['platforms'] for pp in pps if pp['key'] == 'Lyrics'), None)

        self.assertIsNone(lyrics())
        self.assertEqual(lyrics('--write-lyrics'), list(LyricsPP.PLATFORMS))
        self.assertEqual(lyrics('--lyrics-platforms', 'ovh, LRCLIB,ovh'), ['ovh', 'lrclib'])
        self.assertIsNone(lyrics('--lyrics-platforms', 'ovh', '--no-write-lyrics'))
        self.assertRaises(PostProcessingError, LyricsPP, None, ['nowhere'])


if __name__ == '__main__':
    unittest.main()
