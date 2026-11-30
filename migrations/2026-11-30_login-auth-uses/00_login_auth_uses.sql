create table if not exists login_auth_uses (
    kind text not null,
    value_hash text not null,
    expires_at text not null,
    primary key (kind, value_hash)
);
