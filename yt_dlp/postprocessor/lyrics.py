import collections
import difflib
import json
import os
import re
import unicodedata
import urllib.parse

from .common import PostProcessor
from ..networking import Request
from ..networking.exceptions import HTTPError, network_exceptions
from ..utils import PostProcessingError, float_or_none, int_or_none
from ..version import __version__

# lines: [(start time in seconds or None, text)]
# song: the (artist or None, track) that was found
Lyrics = collections.namedtuple('Lyrics', ('lines', 'source', 'note', 'song'), defaults=(None, None))


class LyricsPP(PostProcessor):
    """Looks up the words of a song and saves them next to it: as .lrc with line times, otherwise as .txt

    What was found is added to the fields of the video: lyrics_filepath, lyrics_source and lyrics_song.
    lyrics_incomplete says that nothing was found, but a platform could not be asked.

    To add a platform, write a method `_from_NAME(info, songs)` that returns Lyrics or None,
    and list NAME in PLATFORMS.
    """

    PLATFORMS = {
        'lrclib': 'lrclib.net, often with line times',
        'captions': 'subtitles that were uploaded with the video, with line times',
        'ovh': 'lyrics.ovh, without line times',
    }
    # Line times of a recording of another length would drift away from the song
    MAX_DURATION_DIFF = 3
    MIN_SIMILARITY = 0.8

    _NOISE = r'''(?xi)
        \b(?:official|officiel(?:le)?|offiziell(?:es)?|oficial|video|vid[ée]o|clip|audio|lyrics?|paroles?|letra|songtext|
        subtitles?|sous-titres?|karaok[ée]|remaster(?:ed|is[ée]e?)?|visuali[sz]er|hd|hq|4k|mv|m/v)\b'''

    def __init__(self, downloader=None, platforms=None, song=None):
        """song: (artist, track) where the user knows them better than the video does"""
        super().__init__(downloader)
        self._song = song
        self._platforms = tuple(platforms or self.PLATFORMS)
        for name in self._platforms:
            if name not in self.PLATFORMS:
                raise PostProcessingError(f'Unknown lyrics platform: {name}')

    def run(self, info):
        base = os.path.splitext(self._downloader.prepare_filename(info))[0]
        if not base:
            return [], info
        existing = next(filter(os.path.exists, (f'{base}.lrc', f'{base}.txt')), None)
        if existing and not self.get_param('overwrites'):
            self.to_screen(f'Lyrics are already present: {existing}')
            return [], info

        lyrics = self._find(info)
        if not lyrics:
            self.to_screen(f'No lyrics found on {", ".join(self._platforms)}')
            link = self.search_link({'artist': self._song[0], 'track': self._song[1]} if self._song else info)
            if link:
                self.to_screen(f'You can look for them yourself: {link}')
            return [], info

        timed = lyrics.lines[0][0] is not None
        filename = f'{base}.{"lrc" if timed else "txt"}'
        if lyrics.note:
            self.to_screen(lyrics.note)
        self.to_screen(f'Writing lyrics from {lyrics.source} {"with" if timed else "without"} line times to: {filename}')
        try:
            os.makedirs(os.path.dirname(filename) or '.', exist_ok=True)
            with open(filename, 'w', encoding='utf-8') as f:
                f.write(self.to_text(lyrics.lines))
        except OSError as e:
            self.report_warning(f'Unable to write lyrics: {e}')
            return [], info
        if existing and existing != filename:
            os.remove(existing)  # --force-overwrites: do not leave the old lyrics in the other format
        info.update({
            'lyrics_filepath': filename,
            'lyrics_source': lyrics.source,
            'lyrics_song': lyrics.song and dict(zip(('artist', 'track'), lyrics.song, strict=True)),
        })
        return [], info

    def _find(self, info):
        """The first lyrics with line times, in the order of the platforms, or else the first without"""
        songs, plain, failed = self.guess_songs(info), None, False
        if self._song:
            given = self.guess_songs({'title': ' - '.join(self._song)})[:-1]  # the last is "Title - Artist"
            songs = given + [song for song in songs if song not in given]
        self.write_debug(f'Looking for lyrics of: {songs}')
        for name in self._platforms:
            try:
                found = getattr(self, f'_from_{name}')(info, songs)
            except PostProcessingError as e:
                self.report_warning(f'{name}: {e}')  # Missing lyrics must never stop a download
                failed = True
                continue
            if found and found.lines:
                if found.lines[0][0] is not None:
                    return found
                plain = plain or found
        if failed and not plain:
            info['lyrics_incomplete'] = True
        return plain

    # ------------------------------------------------------------- platforms

    def _from_lrclib(self, info, songs):
        duration, best = float_or_none(info.get('duration')), None
        for artist, track in songs:
            query = {'track_name': track, **({'artist_name': artist} if artist else {})}
            for entry in self._get_json(f'https://lrclib.net/api/search?{urllib.parse.urlencode(query)}') or []:
                if entry.get('instrumental') or not (entry.get('syncedLyrics') or entry.get('plainLyrics')):
                    continue
                likeness = self.similarity(track, entry.get('trackName'))
                if artist:
                    likeness = min(likeness, self.similarity(artist, entry.get('artistName')))
                if likeness < self.MIN_SIMILARITY:
                    continue
                length = float_or_none(entry.get('duration'))
                diff = abs(length - duration) if length and duration else None
                fits = bool(entry.get('syncedLyrics')) and diff is not None and diff <= self.MAX_DURATION_DIFF
                rank = (fits, -(diff if diff is not None else 9999), likeness)
                if not best or rank > best[0]:
                    best = rank, entry, diff, (artist, track)
            if best and best[0][0]:
                break
        if not best:
            return None

        (fits, *_), entry, diff, song = best
        source = f'lrclib.net #{entry["id"]}'
        if fits:
            return Lyrics(self.parse_lrc(entry['syncedLyrics']), source, song=song)
        text = entry.get('plainLyrics') or '\n'.join(line for _, line in self.parse_lrc(entry['syncedLyrics']))
        note = None
        if entry.get('syncedLyrics'):
            note = ('Line times are left out, because the length of the song is unknown' if diff is None
                    else f'Line times are left out: they belong to a recording that differs by {diff:.0f} seconds')
        return Lyrics(self.plain_lines(text), source, note, song)

    def _from_captions(self, info, songs):
        subtitles = {
            lang: formats for lang, formats in (info.get('subtitles') or {}).items()
            if lang != 'live_chat' and formats}
        # Several languages are mostly translations: only the one that is sung is of use
        spoken = (info.get('language') or '').split('-')[0]
        lang = next((x for x in subtitles if spoken and x.split('-')[0] == spoken), None)
        if not lang and len(subtitles) == 1:
            lang = next(iter(subtitles))
        subtitle = lang and next((
            x for x in subtitles[lang]
            if x.get('ext') == 'vtt' and not (x.get('protocol') or '').startswith('m3u8')), None)
        if not subtitle:
            return None
        text = subtitle.get('data') or self._get_text(subtitle['url'], {
            **(info.get('http_headers') or {}), **(subtitle.get('http_headers') or {})})
        return Lyrics(self.parse_vtt(text or ''), f'the subtitles of the video ({lang})')

    def _from_ovh(self, info, songs):
        for artist, track in songs:
            if not artist:
                continue
            path = '/'.join(urllib.parse.quote(x, safe='') for x in (artist, track))
            text = (self._get_json(f'https://api.lyrics.ovh/v1/{path}') or {}).get('lyrics')
            # Some answers start with a heading in French
            lines = self.plain_lines(re.sub(r'^\s*Paroles de la chanson .*\n?', '', text or ''))
            if lines:
                return Lyrics(lines, 'lyrics.ovh', song=(artist, track))
        return None

    def _get_text(self, url, headers=None):
        self.write_debug(f'{self.PP_NAME} query: {url}')
        try:
            with self._downloader.urlopen(Request(url, headers=headers or {})) as response:
                return response.read().decode('utf-8', 'replace')
        except network_exceptions as e:
            if isinstance(e, HTTPError) and e.status == 404:
                return None
            raise PostProcessingError(f'Unable to download lyrics: {e}') from e

    def _get_json(self, url):
        text = self._get_text(url, {'User-Agent': f'yt-dlp-lyrics/{__version__}'})
        try:
            return json.loads(text) if text else None
        except ValueError as e:
            raise PostProcessingError(f'Unexpected answer: {e}') from e

    # ----------------------------------------------------- names of the song

    @classmethod
    def clean(cls, name):
        """Takes away what is not part of a name, such as "(Official Video)" and hashtags"""
        name = re.sub(r'[(\[【][^)\]】]*[)\]】]', lambda m: '' if re.search(cls._NOISE, m[0]) else m[0], name or '')
        name = re.sub(r'(?:^|\s)#\w+', '', name)
        name = re.split(r'\s+[|｜]\s+', name)[0]
        # Without brackets only at the end, as in "Title Lyrics": "Video Games" is a title
        while (shorter := re.sub(rf'{cls._NOISE}\s*$', '', name).rstrip(' -–—|,')) and shorter != name:
            name = shorter
        return re.sub(r'\s+', ' ', name).strip(' -–—|"“”')

    @classmethod
    def guess_songs(cls, info):
        """[(artist or None, track)], the likeliest first"""
        songs = []

        def add(artist, track):
            song = cls.clean(artist) or None, cls.clean(track)
            if song[1] and song not in songs:
                songs.append(song)

        artists = info.get('artists') or [info['artist']] if info.get('artist') or info.get('artists') else []
        if info.get('track') and artists:
            add(', '.join(artists), info['track'])
            add(artists[0], info['track'])
        title = info.get('title') or ''
        parts = re.split(r'\s+[-–—]\s+', title, maxsplit=1)
        if len(parts) == 2:
            add(*parts)
            add(re.split(r'\s*(?:,|&|\bfeat\.?|\bft\.?|\bx\b)\s*', cls.clean(parts[0]), flags=re.I)[0], parts[1])
            add(*reversed(parts))  # "Title - Artist"
        else:
            channel = re.sub(r'(?i)(?:\s+-\s+topic|\s*vevo|\s+official|\s+officiel)$', '', info.get('channel') or info.get('uploader') or '')
            add(artists[0] if artists else channel, info.get('track') or title)
        return songs

    @classmethod
    def search_link(cls, info):
        """A page for the user to open. Genius does not allow programs to collect lyrics, so it is never requested here"""
        song = next(iter(cls.guess_songs(info)), None)
        return song and f'https://genius.com/search?{urllib.parse.urlencode({"q": " ".join(filter(None, song))})}'

    @staticmethod
    def _key(name):
        name = unicodedata.normalize('NFKD', (name or '').casefold())
        return ' '.join(re.findall(r'\w+', ''.join(c for c in name if not unicodedata.combining(c)).replace("'", '').replace('’', '')))

    @classmethod
    def similarity(cls, wanted, found):
        """0 to 1. A name that contains the other as whole words counts nearly as much as the same name"""
        a, b = cls._key(cls.clean(wanted)), cls._key(cls.clean(found))
        if not a or not b:
            return 0
        if a == b:
            return 1
        if f' {a} ' in f' {b} ' or f' {b} ' in f' {a} ':
            return 0.9
        return difflib.SequenceMatcher(None, a, b).ratio()

    # --------------------------------------------------------- text formats

    @staticmethod
    def plain_lines(text):
        lines = [(None, line.strip()) for line in (text or '').strip().splitlines()]
        # Never more than one empty line in a row
        return [x for i, x in enumerate(lines) if x[1] or (i and lines[i - 1][1])]

    @staticmethod
    def parse_lrc(text):
        lines = []
        for raw in (text or '').splitlines():
            stamps = re.findall(r'\[(\d+):(\d+(?:[.:]\d+)?)\]', raw)
            line = re.sub(r'\[\d+:\d+(?:[.:]\d+)?\]|<\d+:\d+(?:\.\d+)?>', '', raw).strip()
            lines.extend((int(m) * 60 + float(s.replace(':', '.')), line) for m, s in stamps if line)
        return sorted(lines, key=lambda x: x[0])

    @staticmethod
    def parse_vtt(text):
        lines = []
        for block in re.split(r'\n\s*\n', text.replace('\r\n', '\n').replace('\r', '\n')):
            mobj = re.search(r'^(?:(\d+):)?(\d+):(\d+)[.,](\d+)[ \t]+-->.*\n?((?:.*\n?)*)', block, re.M)
            if not mobj:
                continue
            hours, minutes, seconds = (int_or_none(x, default=0) for x in mobj.group(1, 2, 3))
            line = re.sub(r'<[^>]*>', '', mobj[5])
            for entity, char in (('&nbsp;', ' '), ('&lrm;', ''), ('&rlm;', ''), ('&lt;', '<'), ('&gt;', '>'), ('&amp;', '&')):
                line = line.replace(entity, char)
            line = re.sub(r'\s+', ' ', re.sub(r'[♪♫#]', ' ', line)).strip()
            # "[Music]" and the like are not sung
            if re.sub(r'[(\[][^)\]]*[)\]]', '', line).strip():
                lines.append((hours * 3600 + minutes * 60 + seconds + float(f'0.{mobj[4]}'), line))
        return lines

    @staticmethod
    def to_text(lines):
        def stamp(start):
            hundredths = round(start * 100)
            return f'[{hundredths // 6000:02d}:{hundredths // 100 % 60:02d}.{hundredths % 100:02d}]'

        return ''.join(f'{"" if start is None else stamp(start)}{line}\n' for start, line in lines)
