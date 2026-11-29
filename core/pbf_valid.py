"""Структурная проверка PBF: все блоки до последнего байта.

Проверка первых четырёх байт после заголовка принимала за карту любой
обрубок: файл из 19 байт с обещанной длиной блока считался готовым.
Здесь последовательно читаются только заголовки блоков и их длины:
данные не распаковываются, поэтому проверка большой карты стоит доли
секунды, но обрезанный или склеенный из разных версий файл не проходит.
"""

from pathlib import Path

# Ограничения спецификации PBF.
MAX_BLOB_HEADER = 64 * 1024
MAX_BLOB_DATA = 32 * 1024 * 1024


def _varint(data, position):
    value = 0
    shift = 0
    while position < len(data):
        byte = data[position]
        position += 1
        value |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return value, position
        shift += 7
        if shift > 63:
            break
    raise ValueError("bad varint")


def _blob_header(data):
    """Тип и размер блока из BlobHeader (protobuf)."""
    position = 0
    blob_type = None
    datasize = None
    while position < len(data):
        key, position = _varint(data, position)
        field = key >> 3
        wire = key & 7
        if wire == 0:
            value, position = _varint(data, position)
            if field == 3:
                datasize = value
        elif wire == 2:
            length, position = _varint(data, position)
            if position + length > len(data):
                raise ValueError("bad length")
            if field == 1:
                blob_type = data[position:position + length].decode(
                    "ascii", "replace")
            position += length
        elif wire == 1:
            position += 8
            if position > len(data):
                raise ValueError("bad fixed64")
        elif wire == 5:
            position += 4
            if position > len(data):
                raise ValueError("bad fixed32")
        else:
            raise ValueError("bad wire type")
    return blob_type, datasize


def looks_like_pbf(path):
    """Целый ли PBF: заголовок и все блоки данных сходятся по длине."""
    path = Path(path)
    try:
        size = path.stat().st_size
        if size < 12:
            return False
        with path.open("rb") as handle:
            position = 0
            blocks = 0
            first = True
            while position < size:
                if size - position < 8:
                    return False
                handle.seek(position)
                raw = handle.read(4)
                if len(raw) < 4:
                    return False
                header_length = int.from_bytes(raw, "big")
                if not 0 < header_length <= MAX_BLOB_HEADER:
                    return False
                header = handle.read(header_length)
                if len(header) < header_length:
                    return False
                blob_type, datasize = _blob_header(header)
                if blob_type is None or datasize is None:
                    return False
                if datasize < 0 or datasize > MAX_BLOB_DATA:
                    return False
                if first:
                    if blob_type != "OSMHeader":
                        return False
                elif blob_type != "OSMData":
                    return False
                length_position = position + 4 + header_length
                handle.seek(length_position)
                raw = handle.read(4)
                if len(raw) < 4:
                    return False
                if int.from_bytes(raw, "big") != datasize:
                    return False
                position = length_position + 4 + datasize
                if position > size:
                    return False
                blocks += 1
                first = False
            # Одного заголовка мало: в настоящей карте есть блок данных.
            return blocks >= 2
    except (OSError, ValueError):
        return False
