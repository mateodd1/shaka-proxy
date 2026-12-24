"""Remux prepared MP4 tracks with libav inside a persistent CPU worker."""
from contextlib import ExitStack
from fractions import Fraction


def remux_mp4(video_path, audio_tracks, output_path, origin_t, timescale,
              subtitle_tracks=(), start_t=0, subtitle_base=0):
    import av

    offset = Fraction(1) - Fraction(origin_t, timescale)
    with ExitStack() as stack:
        tracks = [(video_path, 'video', '')] + [(path, 'audio', lang) for path, lang in audio_tracks]
        output = stack.enter_context(av.open(str(output_path), 'w', format='mpegts', options={
            'mpegts_copyts': '1', 'avoid_negative_ts': 'disabled', 'max_delay': '0',
        }))
        # DVB segments use a segment-relative clock, unlike the MP4 tracks.
        tracks.extend((path, 'subtitle', lang) for path, lang in subtitle_tracks)
        packets = []
        for index, (path, kind, language) in enumerate(tracks):
            fmt = 'mpegts' if kind == 'subtitle' else None
            source = stack.enter_context(av.open(str(path), format=fmt, options={'threads': '1'}))
            stream = next(s for s in source.streams if s.type == kind)
            target = output.add_stream_from_template(stream)
            if language:
                target.metadata['language'] = language
            if kind == 'audio':
                target.disposition = 1 if index == 1 else 0
            elif kind == 'subtitle':
                target.disposition = 0
            track_offset = offset
            if kind == 'subtitle':
                track_offset += Fraction(start_t, timescale) - subtitle_base
            first = len(packets)
            base = stream.time_base
            shift = round(track_offset / base)
            for packet in source.demux(stream):
                if packet.dts is None:
                    continue
                if packet.time_base != base:
                    base = packet.time_base
                    shift = round(track_offset / base)
                packet.dts += shift
                if packet.pts is not None:
                    packet.pts += shift
                timestamp = packet.dts * packet.time_base
                packet.stream = target
                packets.append((timestamp, len(packets), packet))
            if len(packets) == first:
                raise ValueError(f'empty {kind} track')
        for _timestamp, _index, packet in sorted(packets):
            output.mux(packet)
