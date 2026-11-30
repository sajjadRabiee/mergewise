"""No private material in the repo: the scrub gate.

The forbidden strings are listed only as sha256 digests (of the lowercase string), so the plaintext never appears
here. Every tracked or new (not ignored) text file is tokenized line by line; a run of adjacent tokens whose
lowercase text hashes to a forbidden digest fails the test, naming the file and line.

Ticket-key prefixes are different: many are ordinary words (a project called "core", the `SS` of `HH:MM:SS`),
so they are matched only as ticket keys, `PREFIX-123`, case-sensitively, with the digest taken of the uppercase
prefix.
"""
import hashlib
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

FORBIDDEN_SHA256 = [
    "a8c6a80da67ceab3faaf89e8010d9cab058c07a3273ad749c6965ad900f1f046",
    "e498423d689178b7ee79bf9e9f61308b9bc47ce78a16f8fc517e5793ae74d116",
    "23613600b31e044aa656e1da53f756af9c82e23145e584af497dd863726fd7d2",
    "f5cfcb570b7edac2ed16e1a025d50155d6148de7397f4068790cdfc142300070",
    "323ce6094542f195fe9a34f8f04e48d51fb7bb5461a9d1839b9cfa5272044bef",
    "d9a5223b761c375d1263e6e57ebec42d3e0fe3f6f283488d2eb204fb6ff17ee5",
    "3e44fb009899c0f900c1e74cd803b171d70a5d799d2cc933898d78e8d5fc17ca",
    "6dbe9d04efa48bf698d72c1df6829e3c7837219a7869a35f91cc74c5b195052b",
    "467f9cbcd7f732cc155b9e0df39dd3406ff28143c7d9cd9c0e6383d785dc7c0f",
]
# Each forbidden string is 1 to 5 tokens long (a path part like "/home/" is "/", "home", "/").
MAX_NGRAM = 5
TICKET_PREFIX_SHA256 = {
    "6e0dcf0f015a965d2cfb74bc1837354200b43498c60c68f85b39bdf33bbaace5",
    "aa0310e6d5844ec504a043108c28da3d6e76fc06c13058bd08636f9a01306ebe",
    "0e6fac6a3ad129a64c2b9d6eaf6680e4b5f95dcd36949dad585415b017633875",
    "ab46177b907aea131b1345ce48c875a2c8797aa71880bdc6999971de456d6a21",
    "2fa210d13e5f0b01b115f1e24da41a8f6527eae4f0dbbb27fcc0d7f9c14ebe2e",
    "74ca1d86590db7fd94e49b472f109a902c4a8cf6284446eb102eead7b8d3def6",
    "06a1ad637e7f4fbad56e29164490368f0526f429ee39a31dd1180c3722af1e4e",
    "d06069b1af7c29c5678c77af53444426b051b5ec2166de0c37063d059ddd98dc",
    "6c06f9b0c6d6ca976206c54d4505a53cd496591bb3940886d77189654c583726",
    "42a37048cd79bd753133333da5a4949d78c3ca9e3ef789913e51f8af58474c8c",
    "e0d77e09827a6ab79e38e6775a8781b06ba44a143642779a4175f80558c50496",
    "ac4e26c5c0c8f1de6bfc77868cd2eb63792831ae0042aa59b5235f11117f194d",
    "047dc98d822fd7778787bdae63110cb3f5fdc28fe50dcbef525cfd2f8d66bcbb",
    "9a893c4a40f48b73ed9ed49203bf3f4ebe1649a1bf3d46274fc203799ebf8d0b",
    "6814ef46f686990cf4e946f966167b0507e1d642c44e51f61bffb0bba2d4672b",
    "32fec128d6ce8c6f615c1e4550f7335045305c8b91cd073381e1d62642a1c2d6",
    "06192d6ac01458bba7816612d366e3d8a179e9516266bbcb8c11baed0aa44796",
    "15cbe5f066da796145940479d571424695e3077a1de270cb04972942d5b16260",
    "97f4779bbdec827dea24fe4633fd185f9b44aba7f6ead13df9367fc26dc66b4a",
    "02d0c9ca5b0126caa387f9c16bd7e85c02c056a0117835e710d88c697536d2fd",
    "ac3de248f6ec0d8552e6b0972ed2b51ccb7d8e2367f35d1c54f5d7bceee5e34f",
    "5e1924793c578fffb328ccf991d815b453949e787872e97b798b445d833c9a2d",
    "f4eb6a8b3c59a5cc6ddf8199a771550348fcb5bd85d08554c478b045a667c212",
    "3d8a05e2a91f514abfb9c6a0491f189369432f95d6e157de4e0985201898907f",
    "768921a22b8e190c2cfafeb0688f0d58a5f76ee4c7fb369758a208c7ba5e9acb",
    "b870b7809747623def661ded7b0da0e52beddfc50235bbda65f1e8a34350ff7a",
    "673f3ea02451550fd653e02145c45b07ab38298ad3c35b277d8186be2ba503da",
    "4330ed9e72bef6be8f310e5078bc99efad506147eabf4ae02f2eaca615592883",
    "8440b22d60753d72d4a0051d4c2aef70bf7c4c19c675261c6cb9c25f8ec686b3",
    "d1b9e82810531b97d00e024328ddb300161cb0af44502f185c2ee5a7e9b5f3b8",
    "d53772f1a4b72390b2c10003563d60ac8c0e3d216953f414cdefd6008ce283d0",
    "975419bdbd039f3d41a8912a4c1a414886a0153d5e410e422fa46a064a8a644d",
    "358701e9a2b2479b10cd11be0b346a83e6d089c6f4497fa665ab08bbce8caac9",
    "e57c03f2846a11f5d9a0c6e34a25cfa8f170d8d612362d6b5dd33fb7df3e58a4",
    "40d09098e4895681fac2f1dcc0428c0c8700a557e3d25c38ae4a1be5a0e8aab2",
    "91d667d7f30ebf25d035885fa6c60b41b4c55d3d4a5299f2ea306762bf0fe663",
    "8904c61a98dbed62e64054642dff2f3227718c6f6d27d5c435535a036ce66408",
    "e6b38acbc3a148e095ce5c1755e810a6830bc4bfcd059b0def2d69799b9597d2",
    "d28c73c1f907d761a14a757e5dde17839da8bdbc307a7a13d3b1e1ae5b25257a",
    "7ab4f62d323b0ca788f8742708674044b518eb6ca1a508ba4ef0e38adb8579e7",
    "a084b15d88da239d6250ea446ffbd9331fa4a5c7cb990a6d92d6bfdfd30ca4bd",
    "3bedee563e8165abc9ce3975b262d6f5242573eee0eb9246d45786d44256bfcb",
    "e961e779171076bedbea9cc412e632e7f0ef162348f38175b2d26cd7f427bfe6",
    "92f089f2a70df5d960aac7c83dac8bc454c2cb1fa9a8e3061a8f6a84f338f2d1",
    "9855abf415638ee856d6155a3c3607cec713318b80bbb92a362dab625e245a63",
    "9048633c1d73d31d6f4362022954dfe1498e4b2451306d76a7d01225d94f5ac1",
    "4f2e748d0d5222d4d4c216a70b2cfc016d50fdd7c817c49a89b872425136d6a2",
    "b64a63240feae5b246c6b568ac24a6f6d352491fe737aad254a657c9be04201b",
    "286b68e78f026bfece5648de83701c8c97b74a083dce0d33422492e7fbc83fd4",
    "1ed8f0748b4186f626eb3a830be164dedfe2e11e11c342d6b4af467c1b48921d",
    "d1dcd18330e32c9c81baee1744f81a22c2ce18ff658835e9757279fdabd7cf77",
    "36de850cb0ac27a57a81881764c1c1568359f363735db855741760be2b5e5c27",
    "fa675d86a800e06ec5691266c37c0636c71bfa4d7a6534c2c2630bbfc9fbbf96",
    "213fa89433bcabc780995050e433342d6f1a98a41ecf2a0730d8b4dd8816c50f",
    "09324c29c73b19e8fe98c04a27cbd1527f336b365d9748e2479c3da7bdb04768",
    "567d6942cf5211b4321ec51929f02f900a56260d92e6df24be91c909dedd8adb",
}
TOKEN = re.compile(r"[a-z0-9]+|[^a-z0-9\s]")
TICKET_KEY = re.compile(r"\b([A-Z][A-Z0-9]+)-\d+\b")


def _digest(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


FORBIDDEN = set(FORBIDDEN_SHA256)


def _files() -> list[Path]:
    out = subprocess.run(["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"],
                         cwd=ROOT, capture_output=True, check=True).stdout
    return [ROOT / p for p in out.decode().split("\0") if p]


def _hits(line: str) -> list[str]:
    hits = []
    low = line.lower()
    toks = [(m.start(), m.end(), m.group()) for m in TOKEN.finditer(low)]
    for i in range(len(toks)):
        text, end = "", toks[i][0]
        for j in range(i, min(i + MAX_NGRAM, len(toks))):
            if toks[j][0] != end:  # only adjacent tokens (no whitespace between) form one string
                break
            text, end = text + toks[j][2], toks[j][1]
            if _digest(text) in FORBIDDEN:
                hits.append(text)
    hits += [m.group(0) for m in TICKET_KEY.finditer(line) if _digest(m.group(1)) in TICKET_PREFIX_SHA256]
    return hits


def scan(paths) -> list[str]:
    found = []
    for path in paths:
        try:
            data = path.read_bytes()
        except (FileNotFoundError, IsADirectoryError):
            continue
        if b"\0" in data:
            continue  # binary
        for n, line in enumerate(data.decode("utf-8", errors="replace").splitlines(), 1):
            if _hits(line):
                found.append(f"{path.relative_to(ROOT)}:{n}")
    return found


def test_scanner_catches_planted_strings(tmp_path):
    planted = tmp_path / "x.txt"
    planted.write_text("ok line\nclone https://git." + "digi" + "kala.com/a/b\n" + "see " + "PP" + "-12 now\n")
    assert _hits("https://git." + "digi" + "kala.com/a/b")
    assert _hits("ticket " + "PP" + "-12")
    assert not _hits("format HH:MM:SS and the core module")
    assert not _hits("hash b1" + "029afd3 stays one token")


def test_repo_is_scrubbed():
    found = scan(_files())
    assert not found, "forbidden strings in:\n" + "\n".join(found)
