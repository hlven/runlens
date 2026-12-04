import hashlib
import io
import unittest

from logkit import analyze, assistant, basic_log, init, jsonl, result, tool_result, usage
from runlens.errors import InvalidInputError
from runlens.reader import LineReader


def issues(summary):
    return {i["kind"]: (i["severity"], i["count"]) for i in summary["run"]["issues"]}


class EncodingAndLineEndings(unittest.TestCase):
    def test_lf_crlf_bom_and_utf16_give_identical_attempts(self):
        base = basic_log()
        text = base.decode("utf-8")
        ref = analyze(base)
        self.assertEqual(ref["run"]["issues"], [])
        variants = {
            "utf-8": text.replace("\n", "\r\n").encode("utf-8"),
            "utf-8-sig": b"\xef\xbb\xbf" + base,
            "utf-16-le": b"\xff\xfe" + text.encode("utf-16-le"),
            "utf-16-be": b"\xfe\xff" + text.encode("utf-16-be"),
        }
        for encoding, data in variants.items():
            with self.subTest(encoding=encoding):
                s = analyze(data)
                self.assertEqual(s["run"]["encoding"], encoding)
                self.assertEqual(s["attempts"], ref["attempts"])
                self.assertEqual(s["run"]["issues"], [])
                self.assertEqual(s["run"]["sha256"], hashlib.sha256(data).hexdigest())
                self.assertNotEqual(s["run"]["sha256"], ref["run"]["sha256"])

    def test_mixed_line_endings(self):
        data = basic_log()
        lines = data.split(b"\n")
        mixed = lines[0] + b"\r\n" + lines[1] + b"\n" + b"\r\n".join(lines[2:])
        self.assertEqual(analyze(mixed)["attempts"], analyze(data)["attempts"])

    def test_chunk_sizes_do_not_change_results(self):
        data = jsonl(init(model="mödel-🙂"), assistant("👋 你好 שלום", usage=usage()), result(text="✓ 完了"))
        utf16 = b"\xff\xfe" + data.decode("utf-8").encode("utf-16-le")
        for blob in (data, utf16):
            ref = analyze(blob)
            for size in (1, 2, 3, 7, 4096):
                with self.subTest(size=size):
                    self.assertEqual(analyze(blob, chunk_size=size), ref)
        self.assertEqual(ref["attempts"][0]["init_model"], "mödel-🙂")

    def test_reader_hashes_every_raw_byte(self):
        data = b"\xef\xbb\xbf" + basic_log() + b"tail-without-newline"
        reader = LineReader(io.BytesIO(data), chunk_size=5)
        lines = list(reader)
        self.assertEqual(reader.sha256, hashlib.sha256(data).hexdigest())
        self.assertEqual(reader.byte_size, len(data))
        self.assertFalse(lines[-1].terminated)
        self.assertEqual(lines[-1].data, b"tail-without-newline")


class CorruptAndIncomplete(unittest.TestCase):
    def test_incomplete_utf16_newline_preserves_final_result(self):
        text = basic_log().decode("utf-8").replace("\n", "\r\n")
        for bom, encoding in ((b"\xff\xfe", "utf-16-le"), (b"\xfe\xff", "utf-16-be")):
            with self.subTest(encoding=encoding):
                summary = analyze(bom + text.encode(encoding)[:-1], chunk_size=3)
                self.assertEqual(summary["run"]["status"], "success")
                self.assertIn("truncated_tail", issues(summary))

    def test_invalid_utf16_code_unit_is_reported(self):
        data = b"\xff\xfe" + basic_log().decode("utf-8").encode("utf-16-le")
        data = data.replace("file.txt".encode("utf-16-le"), b"\x00\xdc")
        summary = analyze(data, chunk_size=7)
        self.assertEqual(summary["run"]["status"], "success")
        self.assertEqual(issues(summary)["invalid_utf8"], ("warn", 1))

    def test_invalid_utf8_inside_tool_result_is_lossy_but_usable(self):
        data = basic_log().replace(b"file.txt", b"\xff\xfe bad")
        s = analyze(data)
        self.assertEqual(issues(s)["invalid_utf8"], ("warn", 1))
        self.assertEqual(s["run"]["status"], "success")

    def test_cut_inside_multibyte_character(self):
        data = jsonl(init(), assistant("héllo wörld"))
        cut = data[: data.index("ö".encode()) + 1]
        s = analyze(cut)
        self.assertIn("truncated_tail", issues(s))
        self.assertEqual((s["run"]["status"], s["run"]["cause"]), ("incomplete", "truncated"))

    def test_killed_run_without_result_is_interrupted(self):
        s = analyze(jsonl(init(), assistant("working", tool_use=True)))
        self.assertEqual((s["run"]["status"], s["run"]["cause"]), ("incomplete", "interrupted"))
        self.assertEqual(s["attempts"][0]["counts"]["tool_uses"], 1)

    def test_missing_final_newline_is_info_only(self):
        s = analyze(basic_log()[:-1])
        self.assertEqual(issues(s), {"missing_final_newline": ("info", 1)})
        self.assertEqual(s["run"]["status"], "success")

    def test_oversize_lines_are_skipped_with_sniffed_severity(self):
        big = "x" * 5000
        data = jsonl(init(), tool_result(big), assistant(big, msg_id="m9"), result())
        for size in (7, 4096, 1 << 16):
            with self.subTest(chunk=size):
                s = analyze(data, max_line_bytes=1024, chunk_size=size)
                ent = {i["kind"]: i for i in s["run"]["issues"]}["oversize_line"]
                self.assertEqual((ent["count"], ent["severity"], ent["first_line"]), (2, "warn", 2))
                self.assertEqual(s["run"]["warn_count"], 1)
                self.assertEqual(s["run"]["status"], "success")  # the next line parsed normally
        only_user = analyze(jsonl(init(), tool_result(big), result()), max_line_bytes=1024)
        self.assertEqual(issues(only_user)["oversize_line"], ("info", 1))

    def test_line_length_limit_ignores_crlf(self):
        lf = jsonl(init(), assistant(), result())
        crlf = lf.replace(b"\n", b"\r\n")
        longest = max(len(line) for line in lf.split(b"\n"))
        ref = analyze(lf)
        for size in (1, 7, 4096):
            with self.subTest(chunk=size):
                # A line of exactly max_line_bytes is kept, whatever the line ending.
                for data in (lf, crlf):
                    s = analyze(data, max_line_bytes=longest, chunk_size=size)
                    self.assertEqual(s["run"]["issues"], [])
                    self.assertEqual(s["attempts"], ref["attempts"])
                # One byte over is skipped identically for LF and CRLF.
                over = [analyze(d, max_line_bytes=longest - 1, chunk_size=size) for d in (lf, crlf)]
                self.assertIn("oversize_line", issues(over[0]))
                self.assertEqual(over[0]["run"]["issues"], over[1]["run"]["issues"])
                self.assertEqual(over[0]["attempts"], over[1]["attempts"])

    def test_blank_lines_and_mid_stream_bom(self):
        data = jsonl(init(), assistant()) + b"\n  \r\n" + b"\xef\xbb\xbf" + jsonl(tool_result(), result())
        s = analyze(data)
        self.assertEqual(issues(s), {"blank_line": ("info", 2), "bom_in_stream": ("info", 1)})
        self.assertEqual(s["run"]["warn_count"], 0)
        self.assertEqual(s["run"]["status"], "success")

    def test_malformed_middle_line_does_not_stop_segmentation(self):
        data = jsonl(init(), assistant()) + b'{"type": "assistant", "message": {\n' + jsonl(result())
        s = analyze(data)
        self.assertEqual(issues(s), {"malformed_json": ("warn", 1)})
        self.assertEqual(s["run"]["status"], "success")

    def test_unusable_inputs_raise(self):
        for data in (b"", b"\n\n", b"not json\n\x00\x01\x02", b'{"type": "future_thing"}\n', b"[1,2]\n"):
            with self.subTest(data=data[:20]):
                with self.assertRaises(InvalidInputError):
                    analyze(data)


if __name__ == "__main__":
    unittest.main()
