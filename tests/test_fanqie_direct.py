# -*- coding: utf-8 -*-
"""Fanqie direct-upstream client: signing vectors, identity, parsing.

Offline only — vectors are copied from MangaDock-extensions
aidoku/fanqie/src/crypto.rs tests (the verified recipe); network behaviour
is exercised with fake sessions.
"""
import base64
import gzip
import hashlib
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from mangadock.services import fanqie_api as fanqie


QUERY = (
    "iid=1234567890123456&device_id=1234567890123457&ac=wifi&channel=43536163a"
    "&aid=1967&app_name=novelapp&version_code=70132&version_name=7.0.1.32"
    "&device_platform=android&os=android&ssmix=a&os_version=10"
    "&device_type=Redmi+Note+7&device_brand=Xiaomi&update_version_code=70132"
    "&manifest_version_code=70132&pv_player=70132"
    "&query=%E4%B8%80%E4%BA%BA%E4%B9%8B%E4%B8%8B&offset=0&passback=&count=20&tab_type=8"
)


class SigningVectorTests(unittest.TestCase):
    def test_sm3(self):
        expected = "66c7f0f462eeedd9d1f2d46bdc10e4e24167c4875cf2f7a2297da02b8f4ba8e0"
        self.assertEqual(fanqie._sm3_pure(b"abc").hex(), expected)
        self.assertEqual(fanqie._sm3(b"abc").hex(), expected)

    def test_argus_without_body(self):
        self.assertEqual(
            fanqie.argus(QUERY, "", 1700000000, 0x12345678),
            "8oFw4ESzxfODSWBhWjnXEj9mthoPcapAyOdF2HLCrw1vm8ML3TgAhxq+32agWxTvV5CbQ2h1UAMdLDL/ySWFqxJ878r9fW726DUeO7wbPh8fWJeWuqtqpHndgvBrSc6cfcrAdlieAG6PM09v9o/uMDYpM23qns5uyt+96Jh3rWSQ+kdHdE5v0aV1LZSGHgLm5RTWwhxdfgSlEEUK2PjJdBvLy5ZniysMhsLmc3jkQGJRi28sjuYhNOWnoQfue1wfvbKtv8IjHA6uBNu7EizczBQr",
        )

    def test_argus_with_body_stub(self):
        stub = hashlib.md5(b"hello").hexdigest()
        self.assertEqual(
            fanqie.argus(QUERY, stub, 1700000000, 0x12345678),
            "8oFw4ESzxfODSWBhWjnXEj9mthoPcapAyOdF2HLCrw1vm8ML3TgAhxq+32agWxTvV5BwkgMoOghjA76Z9Bfuowqy3P9qToxfDD9x8uOTbWnEs18SnoR8h2cRlqq/OjqkFZ2EX7OUyTVYHY58bQZWIDr2gJ574pDQkXbC9eJvSB9YCc+DPElwtSv7CV/yGksLzsGOnyGXng06rP7gpu+51FI553Mqov/qqnQl5uwyCVTmtewy/vMMIZbpO8lo5tufL8h4jn6DN4tagpXTeltEnwpm",
        )

    def test_ladon(self):
        self.assertEqual(
            fanqie.ladon(1700000000, bytes([1, 2, 3, 4])),
            "AQIDBKM7Y7bWnOIUXmTybD6/MpGbuge4sBwUJsyHVivhtMsH",
        )

    def test_quote_plus(self):
        self.assertEqual(fanqie._quote_plus("一人之下"), "%E4%B8%80%E4%BA%BA%E4%B9%8B%E4%B8%8B")
        self.assertEqual(fanqie._quote_plus("Redmi Note 7"), "Redmi+Note+7")

    def test_aes_cbc_vector(self):
        cipher = fanqie._aes_cbc_encrypt(
            b"0123456789abcdef", b"fedcba9876543210",
            b"0123456789abcdef0123456789abcdef",
        )
        self.assertEqual(
            cipher.hex(),
            "6575cf6b37479d9215337ff9767fe786376f15b3f39f4482ed22873642c78314fd2bcba1242b1eee1888011569d38d0a",
        )
        self.assertEqual(
            fanqie._aes_cbc_decrypt(b"0123456789abcdef", b"fedcba9876543210", cipher),
            b"0123456789abcdef0123456789abcdef",
        )

    def test_image_gcm_vector_and_wrong_key(self):
        key = bytes([7] * 32)
        data = (
            bytes([3] * 12)
            + bytes.fromhex("4d9bcf6f3508392117603433993b9b2c85598c83dbb5f31342fef0de91892499")
            + bytes.fromhex("a124cdd95951b7454c0b25fd3dcc039b")
        )
        self.assertEqual(
            fanqie.decrypt_image(data, key.hex()),
            b"hello gcm world hello gcm world!",
        )
        self.assertIsNone(fanqie.decrypt_image(data, bytes([8] * 32).hex()))


class RegistrationTests(unittest.TestCase):
    def test_registration_body_structure_and_roundtrip(self):
        seed = {"device_type": "P30", "device_brand": "Huawei",
                "os_version": "10", "os_api": 30}
        body = fanqie._registration_body(seed, 1700000000000)
        self.assertEqual(body[:6], bytes([116, 99, 5, 16, 0, 0]))
        random_bytes, cipher = body[6:38], body[38:]
        fixed = base64.b64decode(fanqie._REG_FIXED_B64)
        derived = hashlib.sha512(
            hashlib.sha512(random_bytes).digest() + fixed
        ).digest()
        plain = fanqie._aes_cbc_decrypt(derived[:16], derived[16:32], cipher)
        self.assertIsNotNone(plain)
        compressed = plain[64:]
        self.assertEqual(plain[:64], hashlib.sha512(compressed).digest())
        payload = json.loads(gzip.decompress(compressed).decode("utf-8"))
        self.assertEqual(payload["magic_tag"], "ss_app_log")
        self.assertEqual(payload["header"]["aid"], 1967)
        self.assertEqual(payload["header"]["device_model"], "P30")

    def test_parse_registration_response(self):
        self.assertEqual(
            fanqie._parse_registration_response(
                {"device_id_str": "111", "install_id_str": "222"}
            ),
            ("111", "222"),
        )
        self.assertEqual(
            fanqie._parse_registration_response(
                {"device_id": 111, "install_id": 222}
            ),
            ("111", "222"),
        )
        with self.assertRaises(fanqie.FanqieApiError):
            fanqie._parse_registration_response({"install_id_str": "222"})
        with self.assertRaises(fanqie.FanqieApiError):
            fanqie._parse_registration_response({"device_id_str": "111"})

    def test_register_key_roundtrip(self):
        content = fanqie._register_key_content(1234567890123457, b"0123456789abcdef")
        buf = base64.b64decode(content)
        self.assertEqual(
            fanqie._aes_cbc_decrypt(fanqie._SHARED_KEY, buf[:16], buf[16:]),
            (1234567890123457).to_bytes(8, "little"),
        )
        # parse_register_key: iv + AES-CBC(shared, iv, chapter key)
        chapter_key = bytes(range(16))
        iv = b"fedcba9876543210"
        encoded = base64.b64encode(
            iv + fanqie._aes_cbc_encrypt(fanqie._SHARED_KEY, iv, chapter_key)
        ).decode()
        self.assertEqual(fanqie._parse_register_key(encoded), chapter_key)
        self.assertIsNone(fanqie._parse_register_key("!!!not-base64!!!"))

    def test_decrypt_chapter_plain_and_gzipped(self):
        key = bytes(range(16))
        iv = b"0123456789abcdef"
        plain = json.dumps({"picInfos": []}).encode()
        encoded = base64.b64encode(
            iv + fanqie._aes_cbc_encrypt(key, iv, plain)
        ).decode()
        self.assertEqual(fanqie._decrypt_chapter(encoded, key, 0), plain)
        gz_encoded = base64.b64encode(
            iv + fanqie._aes_cbc_encrypt(key, iv, gzip.compress(plain, mtime=0))
        ).decode()
        self.assertEqual(fanqie._decrypt_chapter(gz_encoded, key, 1), plain)


class IdentityPersistenceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="md-fanqie-identity-")
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "instance" / "fanqie_device.json"
        patcher = patch.object(fanqie, "FANQIE_DEVICE_FILE", str(self.path))
        patcher.start()
        self.addCleanup(patcher.stop)

    def _identity(self, device_id="1001"):
        return {
            "device_id": device_id, "iid": "2002", "device_type": "P30",
            "device_brand": "Huawei", "chapter_key_hex": "", "chapter_keyver": "",
        }

    def test_save_load_roundtrip_private_mode(self):
        fanqie._save_identity(self._identity())
        self.assertEqual(fanqie._load_identity(), self._identity())
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)

    def test_load_missing_or_corrupt_returns_none(self):
        self.assertIsNone(fanqie._load_identity())
        self.path.parent.mkdir(parents=True)
        self.path.write_text("{broken", encoding="utf-8")
        self.assertIsNone(fanqie._load_identity())
        self.path.write_text('{"device_id": ""}', encoding="utf-8")
        self.assertIsNone(fanqie._load_identity())

    def test_empty_body_rotates_identity_once(self):
        client = fanqie.FanqieDirectClient(session=MagicMock())
        attempts = []

        def fake_attempt(identity, host, path, extra, body):
            attempts.append(identity["device_id"])
            # First identity always empty body; rotated one succeeds.
            return {"code": 0} if identity["device_id"] == "9999" else None

        with patch.object(client, "_signed_attempt", side_effect=fake_attempt), \
                patch.object(client, "_identity", return_value=self._identity("1001")), \
                patch.object(client, "_fresh_identity",
                             return_value=self._identity("9999")) as fresh, \
                patch.object(fanqie.time, "sleep", return_value=None):
            payload = client.api_call("/bookapi/directory/all_items/v",
                                      (("book_id", "12345678"),))
        self.assertEqual(payload, {"code": 0})
        fresh.assert_called_once()
        self.assertEqual(attempts, ["1001", "1001", "1001", "9999"])

    def test_persistent_empty_body_raises(self):
        client = fanqie.FanqieDirectClient(session=MagicMock())
        with patch.object(client, "_signed_attempt", return_value=None), \
                patch.object(client, "_identity", return_value=self._identity()), \
                patch.object(client, "_fresh_identity",
                             return_value=self._identity("9999")), \
                patch.object(fanqie.time, "sleep", return_value=None):
            with self.assertRaises(fanqie.FanqieApiError):
                client.api_call("/bookapi/directory/all_items/v")


class ParsingTests(unittest.TestCase):
    def test_extract_book_id(self):
        self.assertEqual(fanqie.extract_book_id("7012224483448589319"),
                         "7012224483448589319")
        self.assertEqual(
            fanqie.extract_book_id("https://fanqienovel.com/page/7012224483448589319"),
            "7012224483448589319",
        )
        self.assertEqual(
            fanqie.extract_book_id(
                "https://fanqienovel.com/page/7012224483448589319?enter_from=search"
            ),
            "7012224483448589319",
        )
        with self.assertRaises(fanqie.FanqieApiError):
            fanqie.extract_book_id("https://fanqienovel.com/")

    def test_declared_comic_fields(self):
        # 2026-12-24 live对照: comic genre_type=110/comic_book_type/img_number,
        # novel has none of them.
        self.assertTrue(fanqie._is_declared_comic({"genre_type": "110"}))
        self.assertTrue(fanqie._is_declared_comic({"comic_book_type": "2"}))
        self.assertTrue(fanqie._is_declared_comic({"img_number": "540"}))
        self.assertFalse(fanqie._is_declared_comic(
            {"genre_type": "0", "comic_book_type": "", "img_number": ""}))
        self.assertFalse(fanqie._is_declared_comic({"genre_type": "1"}))

    def _directory_payload(self, book_info):
        return {
            "code": 0,
            "data": {
                "book_info": book_info,
                "item_data_list": [
                    {"item_id": "9001", "title": "第1话"},
                    {"item_id": "9002", "title": "第2话"},
                ],
            },
        }

    def test_resolve_resource_shape(self):
        client = fanqie.FanqieDirectClient(session=MagicMock())
        payload = self._directory_payload({
            "book_id": "7012224483448589319", "book_name": "虹猫蓝兔阿木星",
            "author": "虹猫蓝兔", "abstract": "简介",
            "thumb_url": "https://example.invalid/cover.jpg",
            "genre_type": "110",
        })
        with patch.object(client, "directory", return_value=payload):
            data = client.resolve_resource(
                "https://fanqienovel.com/page/7012224483448589319", "comic")
        self.assertEqual(data["metadata"]["title"], "虹猫蓝兔阿木星")
        self.assertTrue(data["metadata"]["declared_comic"])
        self.assertEqual([c["id"] for c in data["chapters"]], ["9001", "9002"])
        self.assertEqual(data["chapters"][1]["order"], 2)

    def test_resolve_resource_rejects_novel(self):
        client = fanqie.FanqieDirectClient(session=MagicMock())
        payload = self._directory_payload({
            "book_id": "6982529841564224526", "book_name": "我在精神病院学斩神",
            "author": "三九音域", "genre_type": "0",
        })
        with patch.object(client, "directory", return_value=payload):
            with self.assertRaises(fanqie.FanqieApiError) as ctx:
                client.resolve_resource("6982529841564224526", "comic")
        self.assertEqual(ctx.exception.code, "INVALID_TARGET")

    def test_search_parsing(self):
        client = fanqie.FanqieDirectClient(session=MagicMock())
        payload = {
            "code": 0,
            "search_tabs": [{
                "tab_type": 8, "has_more": True,
                "data": [{"book_data": [{
                    "book_id": "7012224483448589319", "book_name": "虹猫蓝兔阿木星",
                    "author": "虹猫蓝兔", "genre_type": "110",
                }]}],
            }],
        }
        with patch.object(client, "api_call", return_value=payload) as api_call:
            result = client.search("一人之下", page=2)
        self.assertEqual(len(result["entries"]), 1)
        self.assertTrue(result["has_next_page"])
        extra = dict(api_call.call_args.args[1])
        self.assertEqual(extra["tab_type"], "8")
        self.assertEqual(extra["offset"], "20")
        self.assertEqual(extra["passback"], "20")


if __name__ == "__main__":
    unittest.main()
