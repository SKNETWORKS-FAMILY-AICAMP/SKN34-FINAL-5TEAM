from app.services.notice_chunker import CHUNK_SIZE, chunk_text, clean_text


def test_clean_text_removes_noise():
    raw = "가나다\x00  라마바\r\n\n\n\n사아자\t\t차카타"
    cleaned = clean_text(raw)
    assert "\x00" not in cleaned and "\r" not in cleaned and "\t" not in cleaned
    assert "\n\n\n" not in cleaned and "  " not in cleaned


def test_short_text_is_one_chunk():
    text = "신청 접수 기간은 2026.10.13부터 2026.10.15까지입니다.\n문의는 콜센터 1600-1004로 하세요."
    assert chunk_text(text) == [text]


def test_chunks_respect_size_and_cover_the_text():
    lines = [f"{i}번째 줄입니다. 임대보증금과 월임대료는 주택형별로 다르게 적용됩니다." for i in range(200)]
    chunks = chunk_text("\n".join(lines))
    assert len(chunks) > 5
    assert all(len(c) <= CHUNK_SIZE + 100 for c in chunks)  # 목표 크기를 크게 넘지 않는다
    joined = "\n".join(chunks)
    assert all(line in joined for line in lines)  # 어떤 줄도 사라지지 않는다


def test_neighbouring_chunks_overlap():
    lines = [f"{i:03d}번 항목: 소득 기준과 자산 기준을 확인하세요." for i in range(120)]
    chunks = chunk_text("\n".join(lines))
    for current, following in zip(chunks, chunks[1:]):
        assert current.split("\n")[-1] in following  # 앞 조각의 마지막 줄이 다음 조각에도 있다


def test_very_long_line_is_split_at_sentence_ends():
    sentence = "입주자는 계약 체결 후 잔금을 납부해야 합니다. "
    chunks = chunk_text(sentence * 100)  # 줄바꿈이 없는 아주 긴 글
    assert len(chunks) > 3 and all(len(c) <= CHUNK_SIZE + 100 for c in chunks)


def test_page_numbers_and_decorations_are_dropped():
    assert chunk_text("- 3 -\n\n----------\n  ") == []


def test_empty_text():
    assert chunk_text("") == [] and chunk_text("   \n\n ") == []
