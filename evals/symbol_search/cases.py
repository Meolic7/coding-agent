"""Three frozen, synthetic API migrations. Only visible files and task are shown to a solver."""

from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Case:
    task: str
    files: dict[str, str]
    # Independently executed behavior checks. Caller checks also detect import-time breaks.
    checks: dict[str, str]
    callers: tuple[str, ...]
    target: str


def package(files: dict[str, str]) -> dict[str, str]:
    result = dict(files)
    for name in files:
        for parent in Path(name).parents:
            if parent.parts:
                result.setdefault(parent.as_posix() + "/__init__.py", "")
    return result


CASES = {
    "same_name": Case(
        "Migrate the shipping label API parcel.shipping.labels.render to render(number, *, "
        "zone). It must return '<zone>-<number padded to 4 digits>'. Migrate every shipping "
        "caller using its existing zone argument. Keep the billing renderer and all public "
        "entry-point signatures unchanged.",
        package(
            {
                "parcel/shipping/labels.py": "def render(number):\n    return f'S{number:04d}'\n",
                "parcel/billing/labels.py": "def render(number):\n    return f'INV-{number}'\n",
                "parcel/web/view.py": (
                    "from parcel.shipping.labels import render\n"
                    "\n"
                    "def label(number, zone):\n"
                    "    return render(number)\n"
                ),
                "parcel/workers/batch.py": (
                    "from parcel.shipping import labels\n"
                    "\n"
                    "def manifest(numbers, zone):\n"
                    "    return [labels.render(n) for n in numbers]\n"
                ),
                "parcel/invoices/export.py": (
                    "from parcel.billing.labels import render\n"
                    "\n"
                    "def invoice(n):\n"
                    "    return render(n)\n"
                ),
            }
        ),
        {
            "api": (
                "from parcel.shipping.labels import render; "
                "assert render(27, zone='N') == 'N-0027'; "
                "require_keyword(render, 'zone')"
            ),
            "web": "from parcel.web.view import label; assert label(5,'W') == 'W-0005'",
            "batch": (
                "from parcel.workers.batch import manifest; "
                "assert manifest([1,12],'E') == ['E-0001','E-0012']"
            ),
            "unrelated": "from parcel.invoices.export import invoice; assert invoice(9)=='INV-9'",
        },
        ("web", "batch"),
        "parcel.shipping.labels.render",
    ),
    "alias": Case(
        "Rename the telemetry serialization function relay.codec.encode to encode_record. "
        "It now requires the keyword-only argument channel, and returns '<channel>:<value>'. "
        "Remove the old public name and migrate all consumers using the channel they already "
        "receive. Preserve existing entry points and the compatibility module's pack export.",
        package(
            {
                "relay/codec.py": "def encode(value):\n    return str(value)\n",
                "relay/compat.py": "from .codec import encode as pack\n",
                "relay/ingress.py": (
                    "from .codec import encode as dump\n"
                    "\n"
                    "def submit(value, channel):\n"
                    "    return dump(value)\n"
                ),
                "relay/jobs/retry.py": (
                    "from ..compat import pack as emit\n"
                    "\n"
                    "def retry(value, channel):\n"
                    "    return emit(value)\n"
                ),
                "relay/persistence.py": (
                    "import relay.codec as wire\n"
                    "\n"
                    "def save(value, channel):\n"
                    "    return wire.encode(value)\n"
                ),
                "relay/display.py": "def title(encode):\n    return encode('status')\n",
            }
        ),
        {
            "api": (
                "import relay.codec as c; "
                "assert not hasattr(c,'encode'); "
                "assert c.encode_record(8,channel='v')=='v:8'; "
                "require_keyword(c.encode_record,'channel')"
            ),
            "submit": "from relay.ingress import submit; assert submit(8,'s')=='s:8'",
            "retry": "from relay.jobs.retry import retry; assert retry(9,'r')=='r:9'",
            "save": "from relay.persistence import save; assert save(7,'d')=='d:7'",
            "compat": "from relay.compat import pack; assert pack(4,channel='c')=='c:4'",
            "unrelated": "from relay.display import title; assert title(str.upper)=='STATUS'",
        },
        ("submit", "retry", "save", "compat"),
        "relay.codec.encode",
    ),
    "cross_file": Case(
        "Update ledger.money.net to net(amount, discount, *, fee), returning amount minus "
        "discount plus fee. Propagate the existing fee through every entry point and helper "
        "that computes a net amount. Preserve the signatures of checkout, preview and nightly. "
        "Unrelated arithmetic must keep its behavior.",
        package(
            {
                "ledger/money.py": "def net(amount, discount):\n    return amount - discount\n",
                "ledger/services/quote.py": (
                    "from ..money import net\n"
                    "\n"
                    "def quote(amount, discount):\n"
                    "    return net(amount, discount)\n"
                ),
                "ledger/routes/cart.py": (
                    "from ledger.services.quote import quote\n"
                    "\n"
                    "def checkout(amount, discount, fee):\n"
                    "    return quote(amount, discount)\n"
                ),
                "ledger/routes/preview.py": (
                    "from ledger.services import quote as service\n"
                    "\n"
                    "def preview(amount, discount, fee):\n"
                    "    return service.quote(amount, discount)\n"
                ),
                "ledger/batch.py": (
                    "from .money import net\n"
                    "\n"
                    "def nightly(rows, fee):\n"
                    "    return [net(a, b) for a,b in rows]\n"
                ),
                "ledger/metrics.py": (
                    "def net(incoming, outgoing):\n    return incoming - outgoing\n"
                ),
            }
        ),
        {
            "api": (
                "from ledger.money import net; "
                "assert net(20,4,fee=3)==19; "
                "require_keyword(net,'fee')"
            ),
            "checkout": "from ledger.routes.cart import checkout; assert checkout(60,10,6)==56",
            "preview": "from ledger.routes.preview import preview; assert preview(17,3,8)==22",
            "nightly": (
                "from ledger.batch import nightly; assert nightly([(6,4),(9,2)],5)==[7,12]"
            ),
            "unrelated": "from ledger.metrics import net; assert net(9,2)==7",
        },
        ("checkout", "preview", "nightly"),
        "ledger.money.net",
    ),
}
