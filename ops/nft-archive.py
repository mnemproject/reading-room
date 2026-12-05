#!/usr/bin/env python3
"""Keep an NFT in a bookmark folder: its metadata JSON and every file it references, under
`<folder>/content/nft/`, with `content/nft/archive.json` (where.nft + content[] for the bookmark record).

    # EVM (ethereum, polygon, base …): tokenURI / uri by eth_call against an RPC you give
    .venv/bin/python ops/nft-archive.py <folder> --chain ethereum --rpc https://… \\
        --contract 0x… --token-id 1234 [--standard auto|erc721|erc1155]

    # Metarium pallet-nfts: Nfts.ItemMetadataOf(collection, item)
    .venv/bin/python ops/nft-archive.py <folder> --chain <chain> --substrate-ws wss://… \\
        --collection 3 --item 7

    # any chain: the metadata URI directly (ipfs://, https://, ar://, data:)
    .venv/bin/python ops/nft-archive.py <folder> --chain tezos --standard fa2 \\
        --contract KT1… --token-id 5 --metadata-uri ipfs://…

Every ipfs:// URI is CID-verified against the kept bytes with kubo (`ipfs` on PATH). Exits 2 when the
metadata itself could not be fetched; media failures are listed in archive.json and on stderr.
Nothing here talks to the Reading Room or signs anything: it only fills a folder.
"""
from __future__ import annotations

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from readingroom import nft  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    ap.add_argument("folder", help="the bookmark folder; files go under <folder>/content/nft/")
    ap.add_argument("--chain", help="chain name (ethereum, polygon, base, tezos, <your chain> …)")
    ap.add_argument("--standard", default="auto",
                    choices=["auto", "erc721", "erc1155", "pallet-nfts", "fa2", "metaplex", "other"])
    ap.add_argument("--contract", help="contract address (EVM) or other contract id")
    ap.add_argument("--token-id", help="token id (decimal or 0x hex)")
    ap.add_argument("--rpc", help="EVM JSON-RPC URL")
    ap.add_argument("--substrate-ws", help="Substrate websocket URL (pallet-nfts)")
    ap.add_argument("--collection", help="pallet-nfts collection id")
    ap.add_argument("--item", help="pallet-nfts item id")
    ap.add_argument("--metadata-uri", help="the metadata URI, given directly")
    ap.add_argument("--chain-id", help="chain id to record (EVM id or genesis hash) with --metadata-uri")
    ap.add_argument("--gateway", action="append", help="IPFS gateway base (repeatable; default "
                    + ", ".join(nft.DEFAULT_GATEWAYS) + ")")
    ap.add_argument("--max-bytes", type=int, default=nft.DEFAULT_MAX_BYTES, help="max bytes per file")
    ap.add_argument("--max-files", type=int, default=nft.DEFAULT_MAX_FILES, help="max media files")
    ap.add_argument("--timeout", type=float, default=nft.DEFAULT_TIMEOUT, help="seconds per request")
    a = ap.parse_args(argv)

    if a.substrate_ws and a.standard == "auto":
        a.standard = "pallet-nfts"
    chain = a.chain or ("metarium" if a.substrate_ws else None)
    if not chain:
        ap.error("--chain is required")
    try:
        r = nft.resolve(rpc=a.rpc, contract=a.contract, token_id=a.token_id,
                        standard=a.standard if a.rpc or a.metadata_uri else "auto",
                        substrate_ws=a.substrate_ws, collection=a.collection, item=a.item,
                        metadata_uri=a.metadata_uri, timeout=a.timeout)
    except Exception as e:  # noqa: BLE001 - the resolver failing is the whole run failing
        print(f"nft-archive: could not resolve the metadata URI: {e}", file=sys.stderr)
        return 2
    print(f"metadata URI: {r['metadata_uri'][:200]}", file=sys.stderr)
    archive = nft.archive_nft(
        a.folder, metadata_uri=r["metadata_uri"], chain=chain, token_id=r["token_id"],
        standard=r.get("standard"), contract=r.get("contract"),
        chain_id=r.get("chain_id") or a.chain_id, observed_at_block=r.get("observed_at_block"),
        gateways=a.gateway or nft.DEFAULT_GATEWAYS, max_bytes=a.max_bytes, max_files=a.max_files,
        timeout=a.timeout)
    print(json.dumps(archive, indent=2))
    for e in archive["errors"]:
        print(f"nft-archive: {e.get('field') or e.get('path')}: {e['error']}", file=sys.stderr)
    if not archive.get("ok"):
        print("nft-archive: the metadata could not be kept", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
