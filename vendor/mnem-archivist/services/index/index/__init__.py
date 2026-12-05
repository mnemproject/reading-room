"""mnem lookup-path index — the control plane behind the media server.

Owns path→kuri resolution, the `root_kuri`, and (later) content authorization + capability minting.
This package starts with the persistence layer: the lookup-path `Repository`."""
