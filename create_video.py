"""Create an MP4 from photos, audio, and optional UTF-8 SRT lyrics."""

import argparse
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile


SIZES = {"landscape": (1920, 1080), "portrait": (1080, 1920), "square": (1080, 1080)}
PHOTO_EXTENSIONS = {'.jpg', '.jpeg', '.png', '.webp', '.bmp', '.tif', '.tiff', '.ppm'}


def collect_photos(photos, directory=None):
    if directory is not None:
        if photos:
            raise ValueError('Use photo paths or --photos-dir, not both')
        if not directory.is_dir():
            raise ValueError(f'Photo directory does not exist: {directory}')
        photos = sorted((path for path in directory.iterdir()
                         if path.is_file() and path.suffix.lower() in PHOTO_EXTENSIONS),
                        key=lambda path: (path.name.casefold(), path.name))
    if not photos:
        raise ValueError('Provide at least one photo or a --photos-dir containing images')
    resolved = [path.resolve() for path in photos]
    if len(set(resolved)) != len(resolved):
        raise ValueError('Duplicate photo paths supplied; each photo should appear once')
    # Promote one designated opening image; preserve every other photo's order.
    first = next((path for name in ('first.jpg', 'first.png') for path in photos
                  if path.name.casefold() == name), None)
    if first is not None:
        photos = [first] + [path for path in photos if path != first]
    return photos


def slideshow_timing(duration, count, fade):
    """Center transitions on equal-sized slots without shortening the song."""
    if not math.isfinite(duration) or duration <= 0 or count < 1:
        raise ValueError('Slideshow requires a positive audio duration and photo count')
    if not math.isfinite(fade) or fade < 0:
        raise ValueError('Fade duration must be finite and nonnegative')
    slot = duration / count
    fade = min(fade, slot) if count > 1 else 0
    lengths = [slot + (fade / 2 if index > 0 else 0)
               + (fade / 2 if index < count - 1 else 0) for index in range(count)]
    offsets = [index * slot - fade / 2 for index in range(1, count)]
    return lengths, offsets, fade


def audio_duration(audio, ffmpeg, ffprobe=None):
    if ffprobe:
        executable = shutil.which(ffprobe)
    else:
        sibling = Path(ffmpeg).with_name('ffprobe.exe' if os.name == 'nt' else 'ffprobe')
        executable = str(sibling) if sibling.is_file() else shutil.which('ffprobe')
    if not executable:
        raise ValueError('Multiple photos require ffprobe alongside FFmpeg, on PATH, or passed with --ffprobe')
    result = subprocess.run([executable, '-v', 'error', '-select_streams', 'a:0',
                             '-show_entries', 'stream=duration:format=duration', '-of', 'json', str(audio.resolve())],
                            check=True, capture_output=True, text=True)
    metadata = json.loads(result.stdout)
    if not metadata.get('streams'):
        raise ValueError('Input has no audio stream')
    value = metadata['streams'][0].get('duration')
    if value in (None, 'N/A'):
        value = metadata.get('format', {}).get('duration')
    duration = float(value)
    if not math.isfinite(duration) or duration <= 0:
        raise ValueError('Cannot determine a positive audio duration')
    return duration


def slideshow_graph(count, width, height, fit, dim, offsets, fade, subtitles=False, custom_font=False):
    if fit == 'cover':
        scale = f'scale={width}:{height}:force_original_aspect_ratio=increase,crop={width}:{height}'
    else:
        scale = f'scale={width}:{height}:force_original_aspect_ratio=decrease,pad={width}:{height}:(ow-iw)/2:(oh-ih)/2'
    graph = [f'[{index}:v:0]{scale},setsar=1,fps=30,format=yuv420p,settb=AVTB,setpts=PTS-STARTPTS[p{index}]'
             for index in range(count)]
    current = 'p0'
    if count > 1 and fade == 0:
        graph.append(''.join(f'[p{index}]' for index in range(count)) + f'concat=n={count}:v=1:a=0[slides]')
        current = 'slides'
    else:
        for index, offset in enumerate(offsets, 1):
            graph.append(f'[{current}][p{index}]xfade=transition=fade:duration={fade:.6f}:offset={offset:.6f}[mix{index}]')
            current = f'mix{index}'
    # Apply the caption layer only once, after every photo transition.
    overlay = f'[{current}]drawbox=color=black@{dim}:t=fill'
    if subtitles:
        overlay += ',ass=filename=lyrics.ass' + (':fontsdir=fonts' if custom_font else '')
    graph.append(overlay + ',format=yuv420p[video]')
    return ';\n'.join(graph)


def ass_time(value):
    match = re.fullmatch(r"(\d+):(\d{2}):(\d{2}),(\d{3})", value)
    if not match:
        raise ValueError(f"Invalid SRT timestamp: {value}")
    h, m, s, ms = map(int, match.groups())
    if m >= 60 or s >= 60:
        raise ValueError(f"Invalid SRT timestamp: {value}")
    return ((h * 60 + m) * 60 + s) * 1000 + ms


def format_ass_time(ms):
    total = ms // 10
    seconds, cs = divmod(total, 100)
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02}:{seconds:02}.{cs:02}"


CJK = '\u3400-\u9fff\uf900-\ufaff\U00020000-\U0002fa1f'


def sung_units(text):
    """Count CJK characters and other words, roughly one sung syllable each."""
    if pair := pinyin_pair(text):
        text = pair[0]  # The pinyin line is sung along with its characters, not after them.
    return len(re.findall(r'[' + CJK + r']|[^\W_' + CJK + r']+', text.replace(r'\N', ' ')))


def trim_early_starts(cues, slack=1.25, lead_ms=500):
    """Delay cues stretched over instrumental gaps, e.g. Whisper cues starting at 0:00.

    Uses the song's median pace per sung unit; a cue lasting much longer than its
    text needs is shortened from the start so it appears near the vocals.
    """
    rates = sorted((end - start) / units for start, end, text in cues if (units := sung_units(text)))
    if not rates:
        return cues
    pace = rates[len(rates) // 2]
    trimmed = []
    for start, end, text in cues:
        units = sung_units(text)
        longest = round(units * pace * slack) + lead_ms
        if units and end - start > longest:
            start = end - longest
        trimmed.append((start, end, text))
    return trimmed


def karaoke_units(text):
    """Split text into [piece, weight] karaoke units, one per sung character or word."""
    cjk = CJK
    pieces = re.findall(r'\\N|[' + cjk + r']|\s+|[^\s\\' + cjk + r']+', text)
    units = []
    prefix = ''
    for piece in pieces:
        if piece != r'\N' and any(char.isalnum() for char in piece):
            units.append([prefix + piece, sum(char.isalnum() for char in piece)])
            prefix = ''
        elif units:
            units[-1][0] += piece
        else:
            prefix += piece
    return units


def pinyin_pair(text):
    """Return (chinese, pinyin) when a cue is a Chinese line plus its one-syllable-per-unit pinyin line."""
    lines = text.split(r'\N')
    if (len(lines) == 2 and re.search('[' + CJK + ']', lines[0]) and not re.search('[' + CJK + ']', lines[1])
            and len(karaoke_units(lines[0])) == len(karaoke_units(lines[1]))):
        return lines[0], lines[1]
    return None


def karaoke_text(text, duration_cs, style='sweep', weights=None):
    """Estimate timing by text length; SRT supplies no per-word alignment.

    Pass weights (one per unit) to time this text like another line.
    """
    units = karaoke_units(text)
    if not units:
        return text
    if weights:
        units = [[piece, weight] for (piece, _), weight in zip(units, weights)]
    total_weight = sum(weight for _, weight in units)
    elapsed_weight = previous = 0
    output = []
    tag = 'kf' if style == 'sweep' else 'k'
    for piece, weight in units:
        elapsed_weight += weight
        boundary = round(duration_cs * elapsed_weight / total_weight)
        output.append(f'{{\\{tag}{boundary - previous}}}{piece}')
        previous = boundary
    return ''.join(output)


NO_LINE_START = set('，。！？、；：,.!?;:)）」』》”’…')


def letter_spacing(line, font_size):
    """Roomy tracking for Chinese characters; near-default for Latin script."""
    return round(font_size * (0.15 if re.search('[' + CJK + ']', line) else 0.02))


def text_width(text, font_size, spacing):
    """Rough rendered width; errs wide so estimated rows never overflow."""
    width = 0
    for char in text:
        if re.match('[' + CJK + '　-〿＀-￯]', char):
            width += font_size
        elif char.isspace() or char in '.,:;!?\'"()-':
            width += font_size * 0.25
        else:
            width += font_size * (0.6 if char.isupper() else 0.44)
        width += spacing
    return width


def wrap_line(line, max_width, font_size, spacing):
    """Split one lyric line into the fewest balanced rows, preferring spaces and punctuation."""
    line = line.strip()
    tokens = re.findall(r'\s+|[' + CJK + r']|[^\s' + CJK + r']+', line)
    n = len(tokens)

    def row(a, b):
        return ''.join(tokens[a:b]).strip()

    total = text_width(line, font_size, spacing)
    if total <= max_width or n < 2:
        return [line]

    def penalty(i):
        """Prefer breaks after punctuation, then Chinese phrase spaces, then English word spaces."""
        left = row(0, i)[-1:]
        if i == n or left in NO_LINE_START:
            return 0
        if tokens[i].isspace() or tokens[i - 1].isspace():
            return 0 if re.match('[' + CJK + ']', left) else 5
        return 8  # Between CJK characters, mid-phrase.

    points = [0] + [i for i in range(1, n) if tokens[i][0] not in NO_LINE_START] + [n]
    for rows in range(2, len(points)):
        target = total / rows
        best = {0: (0, [])}
        for index in range(rows):
            last = index == rows - 1
            following = {}
            for a, (cost, cuts) in best.items():
                for b in points:
                    if b <= a or last != (b == n):
                        continue
                    text = row(a, b)
                    width = text_width(text, font_size, spacing)
                    if not text or width > max_width:
                        continue
                    score = cost + abs(width - target) / font_size + penalty(b)
                    if b not in following or score < following[b][0]:
                        following[b] = (score, cuts + [b])
            best = following
        if n in best:
            cuts = [0] + best[n][1]
            return [row(a, b) for a, b in zip(cuts, cuts[1:])]
    return [line]  # One unbreakable word; libass wraps it as a fallback.


def wrap_rows(text, max_width, font_size):
    """Wrap each \\N-separated line into (row, spacing) pairs at a given font size."""
    rows = []
    for line in text.split(r'\N'):
        rows += [(row, letter_spacing(row, font_size))
                 for row in wrap_line(line, max_width, font_size, letter_spacing(line, font_size))]
    return rows


def styled_text(rows, font_size):
    """Join wrapped rows with a small spacer row for line spacing, which ASS lacks."""
    gap = rf'\N{{\fs{round(font_size * .35)}}}\h\N'
    return r'{\blur2}' + ''.join((gap if index else '') + rf'{{\fs{font_size}\fsp{spacing}}}' + row
                                 for index, (row, spacing) in enumerate(rows))


def make_ass(srt, width, height, font, font_size, theme, karaoke=False, karaoke_style='sweep', lyrics_start=0,
             lyrics_position='middle', trim_intros=True, karaoke_preview=True):
    """Create fixed-resolution subtitle styles without executing SRT markup."""
    if not re.fullmatch(r"[\w .-]+", font):
        raise ValueError("Font family may contain letters, numbers, spaces, dots, underscores, and hyphens")
    colors = {"gold": "&H0086DFFF", "white": "&H00FFFFFF", "neon": "&H00E8FF9B"}
    margin = round(height * 0.12)
    alignment = 5 if lyrics_position == 'middle' else 2
    header = (
        f"[Script Info]\nScriptType: v4.00+\nPlayResX: {width}\nPlayResY: {height}\n"
        "WrapStyle: 0\nScaledBorderAndShadow: yes\n\n[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
        "Alignment, MarginL, MarginR, MarginV, Encoding\n"
        f"Style: Lyrics,{font},{font_size},{colors[theme]},&H00A0A0A0,&H00101018,&H80000000,"
        f"-1,0,0,0,100,100,0,0,1,{max(3, round(font_size * .05))},2,{alignment},{round(width * .08)},{round(width * .08)},{margin},1\n\n"
        "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )
    cues = []
    for block in re.split(r"\n\s*\n", srt.lstrip('\ufeff').replace('\r\n', '\n').strip()):
        lines = block.splitlines()
        if len(lines) < 3 or not lines[0].isdigit():
            raise ValueError("Expected numbered SRT cues with timestamps and lyric text")
        times = lines[1].split(' --> ')
        if len(times) != 2:
            raise ValueError("Invalid SRT time range")
        start, end = map(ass_time, times)
        if end <= start:
            raise ValueError("SRT cue end must be after its start")
        # Preserve line breaks; neutralize ASS commands in user-supplied lyrics.
        text = r'\N'.join(re.sub(r'</?(?:i|b|u)>', '', line, flags=re.I)
                          .replace('\\', '＼').replace('{', '｛').replace('}', '｝') for line in lines[2:])
        cues.append((start, end, text))
    if trim_intros:
        cues = trim_early_starts(cues)
    threshold = round(lyrics_start * 1000)
    filtered = []
    for start, end, text in cues:
        if end <= threshold:
            continue
        filtered.append((max(start, threshold), end, text))

    preview_font_size = round(font_size * 0.68)
    row_height = font_size * 1.25
    preview_gap = round(font_size * 0.5)

    def preview_position(active_rows):
        """Anchor the upcoming-line preview just past the active block's edge."""
        if lyrics_position == 'middle':
            y = round(height / 2 + active_rows * row_height / 2 + preview_gap)
            return width // 2, y, 8  # \an8: grows downward from a top anchor
        y = round(height - margin - active_rows * row_height - preview_gap)
        return width // 2, y, 2  # \an2: grows upward from a bottom anchor

    def pair_layout(pair, size):
        """Wrap the characters, with each row's pinyin slice and a pinyin size that fits."""
        han_rows = wrap_rows(pair[0], width * .84, size)
        pieces = [piece for piece, _ in karaoke_units(pair[1])]
        pinyin, taken = [], 0
        for row, _ in han_rows:
            count = len(karaoke_units(row))
            pinyin.append(''.join(pieces[taken:taken + count]).strip())
            taken += count
        fit = int(width * .84 / max(text_width(row, 1, 0) for row in pinyin))
        return han_rows, pinyin, min(round(size * .5), fit)

    def pair_text(han_parts, pinyin_parts, han_rows, pinyin_size, size, hidden=None):
        """Interleave each character row with its pinyin directly beneath it."""
        def alpha(is_hidden):
            return '' if hidden is None else r'\alpha&HFF&' if is_hidden else r'\alpha&H00&'
        return r'{\blur2}' + ''.join(
            (rf'\N{{\fs{round(size * .35)}}}\h\N' if index else '')
            + rf'{{\fs{size}\fsp{spacing}{alpha(hidden == "han")}}}' + han
            + rf'\N{{\fs{pinyin_size}\fsp1{alpha(hidden == "pinyin")}}}' + pinyin
            for index, (han, pinyin, (_, spacing)) in enumerate(zip(han_parts, pinyin_parts, han_rows)))

    events = []
    for i, (start, end, text) in enumerate(filtered):
        duration_cs = max(1, end // 10 - start // 10)
        pair = pinyin_pair(text)
        if pair:
            han_rows, pinyin_rows, pinyin_size = pair_layout(pair, font_size)
            active_rows = len(han_rows) * (1 + pinyin_size / font_size)
            han_plain = [row for row, _ in han_rows]
            if karaoke:
                # One \k sweep runs through a whole event, so sweep the characters and the
                # pinyin in two identical events that each hide the other line.
                han_joined = r'\N'.join(han_plain)
                weights = [weight for _, weight in karaoke_units(han_joined)]
                han_swept = karaoke_text(han_joined, duration_cs, karaoke_style).split(r'\N')
                pinyin_swept = karaoke_text(r'\N'.join(pinyin_rows), duration_cs, karaoke_style, weights).split(r'\N')
                formatted_layers = [pair_text(han_swept, pinyin_rows, han_rows, pinyin_size, font_size, 'pinyin'),
                                    pair_text(han_plain, pinyin_swept, han_rows, pinyin_size, font_size, 'han')]
            else:
                formatted_layers = [pair_text(han_plain, pinyin_rows, han_rows, pinyin_size, font_size)]
        else:
            rows = wrap_rows(text, width * .84, font_size)
            active_rows = len(rows)
            if karaoke:
                swept = karaoke_text(r'\N'.join(row for row, _ in rows), duration_cs, karaoke_style)
                formatted_layers = [r'{\blur2}' + ''.join(
                    (rf'\N{{\fs{round(font_size * .35)}}}\h\N' if index else '') + rf'{{\fs{font_size}\fsp{spacing}}}' + part
                    for index, (part, (_, spacing)) in enumerate(zip(swept.split(r'\N'), rows)))]
            else:
                formatted_layers = [styled_text(rows, font_size)]
        display_end = max(start // 10 * 10 + 10, end)
        # Events sharing a layer are pushed apart to avoid collisions, so each stacked copy gets its own.
        for layer, formatted in enumerate(formatted_layers):
            events.append(f"Dialogue: {layer},{format_ass_time(start)},{format_ass_time(display_end)},Lyrics,,0,0,0,,{formatted}\n")

        # Show the next line, dimmed, for the whole time this one is active,
        # like a KTV display, instead of relying on a gap that may not exist.
        if karaoke and karaoke_preview and i + 1 < len(filtered):
            next_start, next_end, next_text = filtered[i + 1]
            if next_start > start:
                x, y, an = preview_position(active_rows)
                dim = rf'{{\an{an}\pos({x},{y})\c&H00A0A0A0&\alpha&H60&}}'
                if next_pair := pinyin_pair(next_text):
                    next_rows, next_pinyin, next_pinyin_size = pair_layout(next_pair, preview_font_size)
                    preview = dim + pair_text([row for row, _ in next_rows], next_pinyin, next_rows,
                                              next_pinyin_size, preview_font_size)
                else:
                    preview_rows = wrap_rows(next_text, width * .84, preview_font_size)
                    preview = dim + r'{\blur2}' + ''.join(
                        (rf'\N{{\fs{round(preview_font_size * .35)}}}\h\N' if index else '') + rf'{{\fs{preview_font_size}\fsp{spacing}}}' + row
                        for index, (row, spacing) in enumerate(preview_rows))
                events.append(f"Dialogue: 0,{format_ass_time(start)},{format_ass_time(next_start)},Lyrics,,0,0,0,,{preview}\n")
    return header + ''.join(events)


def parser():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('audio', type=Path)
    p.add_argument('photos', type=Path, nargs='*', help='One or more photos in playback order')
    p.add_argument('--photos-dir', type=Path, help='Use images from a folder in filename order (not recursive)')
    p.add_argument('--fade', type=float, default=1.0, help='Crossfade duration in seconds; 0 for cuts (default: 1)')
    p.add_argument('-o', '--output', type=Path, help='Output MP4; default: audio filename with .mp4')
    p.add_argument('--srt', type=Path, help='Optional SRT to burn into the video')
    p.add_argument('--lyrics-start', type=float, default=0,
                   help='Hide lyrics before this time in seconds; later cues keep their timestamps')
    p.add_argument('--keep-cue-starts', action='store_true',
                   help='Use SRT start times exactly; by default cues stretched over an instrumental '
                        'intro or break are delayed to match the song\'s singing pace')
    p.add_argument('--karaoke', action='store_true', help='Highlight lyrics progressively using estimated word timing; requires --srt')
    p.add_argument('--karaoke-style', choices=('sweep', 'step'), default='sweep',
                   help='Smooth color sweep (default) or instant word-by-word color changes')
    p.add_argument('--no-karaoke-preview', action='store_true',
                   help='Hide the dimmed upcoming line normally shown below the active one; requires --karaoke')
    p.add_argument('--format', choices=SIZES, default='landscape')
    p.add_argument('--theme', choices=('gold', 'white', 'neon'), default='gold')
    p.add_argument('--font', default='Noto Sans SC Black' if os.name == 'nt' else 'sans-serif', help='Installed font family')
    p.add_argument('--font-file', type=Path, help='Optional TTF/OTF/TTC font to load; also set --font to its family name')
    p.add_argument('--font-size', type=int, default=80, help='Caption size in output pixels (default: 80)')
    p.add_argument('--lyrics-position', choices=('middle', 'bottom'), default='middle',
                   help='Place lyrics in the middle (default) or near the bottom')
    p.add_argument('--fit', choices=('cover', 'contain'), default='cover', help='Crop to fill (default) or preserve entire photo with black bars')
    p.add_argument('--dim', type=float, default=0.25, help='Black overlay opacity from 0 to 1 (default: 0.25)')
    p.add_argument('--seconds', type=float, help='Limit duration for a quick preview')
    p.add_argument('--ffmpeg', default='ffmpeg', help='FFmpeg executable name or path')
    p.add_argument('--ffprobe', help='Optional ffprobe executable path for slideshow duration detection')
    p.add_argument('--overwrite', action='store_true')
    return p


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, 'reconfigure'):
            stream.reconfigure(errors='backslashreplace')
    p = parser()
    args = p.parse_args(argv)
    if args.karaoke and not args.srt:
        p.error('--karaoke requires --srt')
    try:
        photos = collect_photos(args.photos, args.photos_dir)
    except ValueError as error:
        p.error(str(error))
    inputs = [args.audio, *photos] + [path for path in (args.srt, args.font_file) if path]
    for path in inputs:
        if not path.is_file():
            p.error(f"Input file does not exist: {path}")
    output = (args.output or args.audio.with_suffix('.mp4')).resolve()
    if output.suffix.lower() != '.mp4' or not output.parent.is_dir():
        p.error('Output must be an .mp4 file in an existing directory')
    if any(output == path.resolve() or (output.exists() and os.path.samefile(output, path)) for path in inputs):
        p.error('Output must not replace an input file')
    if output.exists() and not args.overwrite:
        p.error('Output already exists; pass --overwrite to replace it')
    if not 0 <= args.dim <= 1 or not 12 <= args.font_size <= 200:
        p.error('--dim must be between 0 and 1; --font-size must be between 12 and 200')
    if args.seconds is not None and not 0 < args.seconds < float('inf'):
        p.error('--seconds must be a finite positive number')
    if not math.isfinite(args.fade) or args.fade < 0:
        p.error('--fade must be a finite nonnegative number')
    if not math.isfinite(args.lyrics_start) or args.lyrics_start < 0:
        p.error('--lyrics-start must be a finite nonnegative number')
    executable = shutil.which(args.ffmpeg)
    if not executable:
        p.error('FFmpeg is missing. Install it (Windows: winget install --id Gyan.FFmpeg --exact), then reopen your terminal or pass --ffmpeg PATH')
    width, height = SIZES[args.format]
    try:
        duration = audio_duration(args.audio, executable, args.ffprobe) if len(photos) > 1 else None
        lengths, offsets, fade = slideshow_timing(duration, len(photos), args.fade) if duration else ([None], [], 0)
        if duration:
            print(f'{len(photos)} photos, {duration / len(photos):.2f}s per slot, {fade:.2f}s crossfades; no repeats.', file=sys.stderr)
        # Fixed relative asset names avoid Windows drive/quote escaping in filters.
        with tempfile.TemporaryDirectory(prefix='lyric-video-', dir=output.parent) as directory:
            work = Path(directory)
            if args.srt:
                (work / 'lyrics.ass').write_text(make_ass(args.srt.read_text(encoding='utf-8-sig'), width, height,
                                                        args.font, args.font_size, args.theme,
                                                        args.karaoke, args.karaoke_style, args.lyrics_start,
                                                        args.lyrics_position, not args.keep_cue_starts,
                                                        not args.no_karaoke_preview),
                                                        encoding='utf-8')
                if args.karaoke:
                    print('Karaoke timing is estimated from SRT line durations; audio vocals are unchanged.', file=sys.stderr)
                if args.font_file:
                    (work / 'fonts').mkdir()
                    shutil.copyfile(args.font_file, work / 'fonts' / ('custom' + args.font_file.suffix))
            graph = slideshow_graph(len(photos), width, height, args.fit, args.dim,
                                    offsets, fade, bool(args.srt), bool(args.font_file))
            command = [str(Path(executable).resolve()), '-hide_banner', '-nostdin', '-y']
            for photo, length in zip(photos, lengths):
                command += ['-loop', '1', '-framerate', '30']
                if length is not None:
                    command += ['-t', f'{length:.6f}']
                command += ['-i', str(photo.resolve())]
            command += ['-i', str(args.audio.resolve()), '-filter_complex_threads', '1',
                       '-filter_complex', graph, '-map', '[video]', '-map', f'{len(photos)}:a:0',
                       '-c:v', 'libx264', '-preset', 'veryfast', '-tune', 'stillimage',
                       '-crf', '20', '-pix_fmt', 'yuv420p', '-c:a', 'aac', '-b:a', '192k',
                       '-shortest', '-movflags', '+faststart']
            limit = min(args.seconds, duration) if args.seconds and duration else args.seconds or duration
            if limit:
                command += ['-t', str(limit)]
            command += ['render.mp4']
            print(f'Rendering {width}x{height} MP4...', file=sys.stderr)
            subprocess.run(command, cwd=work, check=True, stdout=sys.stderr)
            if args.overwrite:
                os.replace(work / 'render.mp4', output)
            else:
                os.link(work / 'render.mp4', output)
    except KeyboardInterrupt:
        print('Cancelled; existing output preserved.', file=sys.stderr)
        return 130
    except (OSError, ValueError, TypeError, subprocess.CalledProcessError) as error:
        print(f'Video export failed: {error}', file=sys.stderr)
        return 1
    print(output)
    return 0


if __name__ == '__main__':
    sys.exit(main())
