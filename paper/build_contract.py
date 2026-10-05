"""Compile paper/contracts/*.sol -> ArbExecutor.json, ArbExecutorV2.json (+ TestSwapper.json for the test suite)."""
import json
import pathlib

import solcx

HERE = pathlib.Path(__file__).parent / "contracts"
solcx.install_solc("0.8.24")
sources = {f.name: {"content": f.read_text(encoding="utf-8")} for f in HERE.glob("*.sol")}
out = solcx.compile_standard({
    "language": "Solidity",
    "sources": sources,
    "settings": {"optimizer": {"enabled": True, "runs": 200}, "evmVersion": "paris",
                 "outputSelection": {"*": {"*": ["abi", "evm.bytecode.object"]}}},
}, solc_version="0.8.24", base_path=str(HERE), allow_paths=[str(HERE)])
for e in out.get("errors", []):
    print(e["severity"], e["formattedMessage"][:300])
for file, name in (("ArbExecutor.sol", "ArbExecutor"), ("ArbExecutorV2.sol", "ArbExecutorV2"),
                   ("TestSwapper.sol", "TestSwapper"), ("TestProxyBid.sol", "TestProxyBid")):
    c = out["contracts"][file][name]
    art = {"abi": c["abi"], "bytecode": "0x" + c["evm"]["bytecode"]["object"],
           "compiler": "solc 0.8.24, optimizer 200 runs, evm paris"}
    (HERE / f"{name}.json").write_text(json.dumps(art, indent=1), encoding="utf-8")
    print(f"{name}: {len(art['bytecode']) // 2} bytes")
