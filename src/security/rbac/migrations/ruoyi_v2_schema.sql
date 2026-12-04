-- RuoYi-FastAPI v2.0.0 (MIT), PostgreSQL identity tables and protocol scopes.
create table sys_dept (
    dept_id bigserial,
    parent_id bigint default 0,
    ancestors varchar(50) default '',
    dept_name varchar(30) default '',
    order_num int4 default 0,
    leader varchar(20) default null,
    phone varchar(11) default null,
    email varchar(50) default null,
    status char(1) default '0',
    del_flag char(1) default '0',
    create_by varchar(64) default '',
    create_time timestamp(3) with time zone,
    update_by varchar(64) default '',
    update_time timestamp(3) with time zone,
    primary key (dept_id)
);

create table sys_user (
    user_id bigserial not null,
    dept_id bigint default null,
    user_name varchar(30) not null,
    nick_name varchar(30) not null,
    user_type varchar(2) default '00',
    email varchar(50) default '',
    phonenumber varchar(11) default '',
    sex char(1) default '0',
    avatar varchar(100) default '',
    time_zone varchar(64) not null default 'auto',
    password varchar(100) default '',
    status char(1) default '0',
    del_flag char(1) default '0',
    login_ip varchar(128) default '',
    login_date timestamp(3) with time zone,
    pwd_update_date timestamp(3) with time zone,
    create_by varchar(64) default '',
    create_time timestamp(3) with time zone,
    update_by varchar(64) default '',
    update_time timestamp(3) with time zone,
    remark varchar(500) default null,
    primary key (user_id)
);

create table sys_role (
    role_id bigserial not null,
    role_name varchar(30) not null,
    role_key varchar(100) not null,
    role_sort int4 not null,
    data_scope char(1) default '1',
    menu_check_strictly smallint default 1,
    dept_check_strictly smallint default 1,
    status char(1) not null,
    del_flag char(1) default '0',
    create_by varchar(64)  default '',
    create_time timestamp(3) with time zone,
    update_by varchar(64)  default '',
    update_time timestamp(3) with time zone,
    remark varchar(500)  default null,
    primary key (role_id)
);

create table sys_menu (
    menu_id bigserial not null,
    menu_name varchar(50) not null,
    parent_id bigint default 0,
    order_num int4 default 0,
    path varchar(200) default '',
    component varchar(255) default null,
    query varchar(255) default null,
    route_name varchar(50) default '',
    is_frame int4 default 1,
    is_cache int4 default 0,
    menu_type char(1) default '',
    visible char(1) default '0',
    status char(1) default '0',
    perms varchar(100) default null,
    icon varchar(100) default '#',
    create_by varchar(64) default '',
    create_time timestamp(3) with time zone,
    update_by varchar(64) default '',
    update_time timestamp(3) with time zone,
    remark varchar(500) default '',
    primary key (menu_id)
);

create table sys_user_role (
    user_id bigint not null,
    role_id bigint not null,
    primary key (user_id, role_id)
);

create table sys_role_menu (
    role_id bigint not null,
    menu_id bigint not null,
    primary key (role_id, menu_id)
);

create table sys_dict_type (
    dict_id bigserial not null,
    dict_name varchar(100) default '',
    dict_type varchar(100) unique default '',
    status char(1) default '0',
    create_by varchar(64) default '',
    create_time timestamp(3) with time zone,
    update_by varchar(64) default '',
    update_time timestamp(3) with time zone,
    remark varchar(500) default null,
    primary key (dict_id)
);

create table sys_dict_data (
    dict_code bigserial not null,
    dict_sort int4 default 0,
    dict_label varchar(100) default '',
    dict_value varchar(100) default '',
    dict_type varchar(100) default '',
    css_class varchar(100) default null,
    list_class varchar(100) default null,
    is_default char(1) default 'N',
    status char(1) default '0',
    create_by varchar(64) default '',
    create_time timestamp(3) with time zone,
    update_by varchar(64) default '',
    update_time timestamp(3) with time zone,
    remark varchar(500) default null,
    primary key (dict_code)
);

create table sys_config (
    config_id serial not null,
    config_name varchar(100) default '',
    config_key varchar(100) default '',
    config_value varchar(500) default '',
    config_type char(1) default 'N',
    create_by varchar(64) default '',
    create_time timestamp(3) with time zone,
    update_by varchar(64) default '',
    update_time timestamp(3) with time zone,
    remark varchar(500) default null,
    primary key (config_id)
);

create table sys_identity_subject (
  identity_id   bigserial    not null,
  user_id       bigint       not null,
  subject_id    varchar(36)  not null,
  auth_version  bigint       not null default 1,
  create_by     varchar(64)  default null,
  create_time   timestamp(3) with time zone  not null,
  update_by     varchar(64)  default null,
  update_time   timestamp(3) with time zone  default null,
  primary key (identity_id),
  constraint uk_identity_subject_user unique (user_id),
  constraint uk_identity_subject_subject unique (subject_id),
  constraint fk_identity_subject_user foreign key (user_id) references sys_user (user_id) on delete restrict
);

create table sys_oauth_client (
  client_pk                            bigserial     not null,
  client_id                            varchar(64)   not null,
  client_name                          varchar(100)  not null,
  client_type                          varchar(20)   not null,
  token_endpoint_auth_method           varchar(32)   not null,
  grant_types                          jsonb         not null,
  response_types                       jsonb         not null,
  subject_type                         varchar(16)   not null default 'public',
  require_pkce                         smallint      not null default 1,
  require_consent                      smallint      not null default 1,
  trusted_client                       smallint      not null default 0,
  policy_version                       bigint        not null default 1,
  id_token_signed_response_alg         varchar(16)   not null default 'RS256',
  access_token_ttl_seconds             int4          default null,
  refresh_token_idle_seconds           int4          default null,
  refresh_token_absolute_seconds       int4          default null,
  logo_uri                             varchar(500)  default null,
  policy_uri                           varchar(500)  default null,
  tos_uri                              varchar(500)  default null,
  backchannel_logout_session_required  smallint      not null default 1,
  status                               char(1)       not null default '0',
  create_by                            varchar(64)   not null default '',
  create_time                          timestamp(3) with time zone   not null,
  update_by                            varchar(64)   not null default '',
  update_time                          timestamp(3) with time zone   not null,
  remark                               varchar(500)  default null,
  primary key (client_pk),
  constraint uk_oauth_client_client_id unique (client_id)
);

create table sys_oauth_client_secret (
  secret_id     varchar(36)   not null,
  client_pk     bigint        not null,
  secret_hash   varchar(100)  not null,
  secret_hint   varchar(12)   not null,
  status        varchar(16)   not null default 'active',
  not_before    timestamp(3) with time zone   not null,
  expires_at    timestamp(3) with time zone   default null,
  last_used_at  timestamp(3) with time zone   default null,
  create_by     varchar(64)   not null,
  create_time   timestamp(3) with time zone   not null,
  revoked_by    varchar(64)   default null,
  revoked_at    timestamp(3) with time zone   default null,
  primary key (secret_id),
  constraint fk_oauth_client_secret_client foreign key (client_pk) references sys_oauth_client (client_pk) on delete restrict
);

create table sys_oauth_client_uri (
  uri_id       bigserial      not null,
  client_pk    bigint         not null,
  uri_type     varchar(32)    not null,
  uri          varchar(1000)  not null,
  uri_hash     char(64)       not null,
  is_default   smallint       not null default 0,
  status       char(1)        not null default '0',
  create_time  timestamp(3) with time zone    not null,
  primary key (uri_id),
  constraint uk_oauth_client_uri_hash unique (client_pk, uri_type, uri_hash),
  constraint fk_oauth_client_uri_client foreign key (client_pk) references sys_oauth_client (client_pk) on delete restrict
);

create table sys_oauth_resource (
  resource_pk               bigserial     not null,
  resource_id               varchar(64)   not null,
  resource_name             varchar(100)  not null,
  audience                  varchar(500)  not null,
  token_format              varchar(16)   not null default 'jwt',
  signing_alg               varchar(16)   not null default 'RS256',
  access_token_ttl_seconds  int4          default null,
  introspection_client_pk   bigint        default null,
  allowed_claims            jsonb         not null,
  status                    char(1)       not null default '0',
  create_by                 varchar(64)   not null,
  create_time               timestamp(3) with time zone   not null,
  update_by                 varchar(64)   not null,
  update_time               timestamp(3) with time zone   not null,
  remark                    varchar(500)  default null,
  primary key (resource_pk),
  constraint uk_oauth_resource_resource_id unique (resource_id),
  constraint uk_oauth_resource_audience unique (audience),
  constraint fk_oauth_resource_introspection_client foreign key (introspection_client_pk) references sys_oauth_client (client_pk) on delete restrict
);

create table sys_oauth_scope (
  scope_pk          bigserial     not null,
  scope_code        varchar(100)  not null,
  scope_name        varchar(100)  not null,
  scope_type        varchar(16)   not null,
  resource_pk       bigint        default null,
  claims            jsonb         not null,
  consent_required  smallint      not null default 1,
  sensitive         smallint      not null default 0,
  status            char(1)       not null default '0',
  create_by         varchar(64)   not null,
  create_time       timestamp(3) with time zone   not null,
  update_by         varchar(64)   not null,
  update_time       timestamp(3) with time zone   not null,
  remark            varchar(500)  default null,
  primary key (scope_pk),
  constraint uk_oauth_scope_code unique (scope_code),
  constraint fk_oauth_scope_resource foreign key (resource_pk) references sys_oauth_resource (resource_pk) on delete restrict
);

create table sys_oauth_client_scope (
  client_pk       bigint       not null,
  scope_pk        bigint       not null,
  is_default      smallint     not null default 0,
  pre_authorized  smallint     not null default 0,
  claim_filter    jsonb        default null,
  create_time     timestamp(3) with time zone  not null,
  primary key (client_pk, scope_pk),
  constraint fk_oauth_client_scope_client foreign key (client_pk) references sys_oauth_client (client_pk) on delete restrict,
  constraint fk_oauth_client_scope_scope foreign key (scope_pk) references sys_oauth_scope (scope_pk) on delete restrict
);

create table sys_oauth_client_resource (
  client_pk    bigint       not null,
  resource_pk  bigint       not null,
  is_default   smallint     not null default 0,
  create_time  timestamp(3) with time zone  not null,
  primary key (client_pk, resource_pk),
  constraint fk_oauth_client_resource_client foreign key (client_pk) references sys_oauth_client (client_pk) on delete restrict,
  constraint fk_oauth_client_resource_resource foreign key (resource_pk) references sys_oauth_resource (resource_pk) on delete restrict
);

create table sys_oauth_access_policy (
  user_id       bigint        not null,
  client_pk     bigint        not null,
  access_status varchar(16)   not null default 'allowed',
  reason        varchar(200),
  update_by     varchar(64)   not null,
  update_time   timestamp(3) with time zone not null,
  primary key (user_id, client_pk),
  constraint fk_oauth_access_user foreign key (user_id) references sys_user (user_id) on delete restrict,
  constraint fk_oauth_access_client foreign key (client_pk) references sys_oauth_client (client_pk) on delete restrict
);

create table sys_oauth_grant (
  grant_id               varchar(36)   not null,
  user_id                bigint        not null,
  subject_id             varchar(36)   not null,
  client_pk              bigint        not null,
  granted_scopes         jsonb         not null,
  granted_resources      jsonb         not null,
  remembered_scopes      jsonb         default null,
  remembered_resources   jsonb         default null,
  client_policy_version  bigint        not null,
  status                 varchar(16)   not null default 'active',
  consented_at           timestamp(3) with time zone   not null,
  expires_at             timestamp(3) with time zone   default null,
  revoked_at             timestamp(3) with time zone   default null,
  revoke_reason          varchar(200)  default null,
  last_used_at           timestamp(3) with time zone   default null,
  primary key (grant_id),
  constraint fk_oauth_grant_user foreign key (user_id) references sys_user (user_id) on delete restrict,
  constraint fk_oauth_grant_client foreign key (client_pk) references sys_oauth_client (client_pk) on delete restrict
);

create table sys_sso_session (
  sid                  varchar(36)   not null,
  session_secret_hash  char(64)      not null,
  user_id              bigint        not null,
  subject_id           varchar(36)   not null,
  auth_version         bigint        not null,
  auth_time            timestamp(3) with time zone   not null,
  last_seen_at         timestamp(3) with time zone   not null,
  idle_expires_at      timestamp(3) with time zone   not null,
  absolute_expires_at  timestamp(3) with time zone   not null,
  acr                  varchar(100)  not null,
  amr                  jsonb         not null,
  remember_me          smallint      not null default 0,
  ip_address           varchar(128)  default null,
  user_agent_hash      char(64)      default null,
  status               varchar(16)   not null default 'active',
  revoked_at           timestamp(3) with time zone   default null,
  revoke_reason        varchar(200)  default null,
  create_time          timestamp(3) with time zone   not null,
  primary key (sid),
  constraint fk_sso_session_user foreign key (user_id) references sys_user (user_id) on delete restrict
);

create table sys_sso_session_client (
  sid           varchar(36)                  not null,
  client_pk     bigint                       not null,
  create_time   timestamp(3) with time zone  not null,
  last_used_at  timestamp(3) with time zone  not null,
  primary key (sid, client_pk),
  constraint fk_sso_session_client_sid foreign key (sid) references sys_sso_session (sid) on delete restrict,
  constraint fk_sso_session_client_client foreign key (client_pk) references sys_oauth_client (client_pk) on delete restrict
);

create table sys_oauth_refresh_token (
  token_id              varchar(36)   not null,
  token_hash            char(64)      not null,
  family_id             varchar(36)   not null,
  parent_token_id       varchar(36)   default null,
  replaced_by_token_id  varchar(36)   default null,
  grant_id              varchar(36)   not null,
  user_id               bigint        not null,
  subject_id            varchar(36)   not null,
  auth_version          bigint        not null,
  client_pk             bigint        not null,
  sid                   varchar(36)   not null,
  scopes                jsonb         not null,
  resources             jsonb         not null,
  status                varchar(24)   not null default 'active',
  issued_at             timestamp(3) with time zone   not null,
  last_used_at          timestamp(3) with time zone   default null,
  idle_expires_at       timestamp(3) with time zone   not null,
  absolute_expires_at   timestamp(3) with time zone   not null,
  revoked_at            timestamp(3) with time zone   default null,
  revoke_reason         varchar(200)  default null,
  reuse_detected_at     timestamp(3) with time zone   default null,
  primary key (token_id),
  constraint uk_oauth_refresh_token_hash unique (token_hash),
  constraint fk_oauth_refresh_parent foreign key (parent_token_id) references sys_oauth_refresh_token (token_id) on delete restrict,
  constraint fk_oauth_refresh_replaced_by foreign key (replaced_by_token_id) references sys_oauth_refresh_token (token_id) on delete restrict,
  constraint fk_oauth_refresh_grant foreign key (grant_id) references sys_oauth_grant (grant_id) on delete restrict,
  constraint fk_oauth_refresh_user foreign key (user_id) references sys_user (user_id) on delete restrict,
  constraint fk_oauth_refresh_client foreign key (client_pk) references sys_oauth_client (client_pk) on delete restrict,
  constraint fk_oauth_refresh_sid foreign key (sid) references sys_sso_session (sid) on delete restrict
);

create table sys_oidc_signing_key (
  key_pk                  bigserial      not null,
  kid                     varchar(100)   not null,
  key_use                 varchar(16)    not null default 'sig',
  alg                     varchar(16)    not null default 'RS256',
  public_jwk              jsonb          not null,
  private_key_ref         varchar(1000)  default null,
  private_key_ciphertext  text           default null,
  status                  varchar(16)    not null,
  publish_at              timestamp(3) with time zone    not null,
  signing_start_at        timestamp(3) with time zone    default null,
  signing_stop_at         timestamp(3) with time zone    default null,
  remove_from_jwks_at     timestamp(3) with time zone    default null,
  create_by               varchar(64)    not null,
  create_time             timestamp(3) with time zone    not null,
  remark                  varchar(500)   default null,
  primary key (key_pk),
  constraint uk_oidc_signing_key_kid unique (kid),
  constraint ck_oidc_signing_key_private_material check (num_nonnulls(private_key_ref, private_key_ciphertext) = 1)
);

create table sys_oauth_audit_log (
  event_id      bigserial     not null,
  trace_id      varchar(64)   default null,
  event_type    varchar(64)   not null,
  result        varchar(16)   not null,
  risk_level    varchar(16)   not null default 'normal',
  client_id     varchar(64)   default null,
  resource_id   varchar(64)   default null,
  user_id       bigint        default null,
  subject_id    varchar(36)   default null,
  sid           varchar(36)   default null,
  grant_id      varchar(36)   default null,
  token_id      varchar(36)   default null,
  ip_address    varchar(128)  default null,
  user_agent    varchar(500)  default null,
  failure_code  varchar(64)   default null,
  detail        jsonb         default null,
  create_time   timestamp(3) with time zone   not null,
  primary key (event_id)
);

create table sys_oauth_audit_archive (
  event_id      bigint        not null,
  trace_id      varchar(64)   default null,
  event_type    varchar(64)   not null,
  result        varchar(16)   not null,
  risk_level    varchar(16)   not null,
  client_id     varchar(64)   default null,
  resource_id   varchar(64)   default null,
  user_id       bigint        default null,
  subject_id    varchar(36)   default null,
  sid           varchar(36)   default null,
  grant_id      varchar(36)   default null,
  token_id      varchar(36)   default null,
  ip_address    varchar(128)  default null,
  user_agent    varchar(500)  default null,
  failure_code  varchar(64)   default null,
  detail        jsonb         default null,
  create_time   timestamp(3) with time zone   not null,
  archived_at   timestamp(3) with time zone   not null,
  primary key (event_id)
);

create index idx_identity_subject_auth_version on sys_identity_subject (auth_version);

create index idx_oauth_client_status on sys_oauth_client (status);

create index idx_oauth_client_secret_client on sys_oauth_client_secret (client_pk, status);

create index idx_oauth_client_uri_type on sys_oauth_client_uri (client_pk, uri_type, status);

create index idx_oauth_resource_status on sys_oauth_resource (status);

create index idx_oauth_scope_status on sys_oauth_scope (status);

create index idx_oauth_scope_resource on sys_oauth_scope (resource_pk);

create index idx_oauth_client_scope_scope on sys_oauth_client_scope (scope_pk);

create index idx_oauth_client_resource_resource on sys_oauth_client_resource (resource_pk);

create index idx_oauth_grant_user on sys_oauth_grant (user_id, status);

create index idx_oauth_grant_client on sys_oauth_grant (client_pk, status);

create index idx_oauth_grant_user_client on sys_oauth_grant (user_id, client_pk, status);

create index idx_sso_session_user on sys_sso_session (user_id, status);

create index idx_sso_session_idle on sys_sso_session (status, idle_expires_at);

create index idx_sso_session_absolute on sys_sso_session (status, absolute_expires_at);

create index idx_sso_session_client_client on sys_sso_session_client (client_pk);

create index idx_oauth_refresh_family on sys_oauth_refresh_token (family_id, status);

create index idx_oauth_refresh_user on sys_oauth_refresh_token (user_id, status);

create index idx_oauth_refresh_client on sys_oauth_refresh_token (client_pk, status);

create index idx_oauth_refresh_sid on sys_oauth_refresh_token (sid, status);

create index idx_oauth_refresh_expire on sys_oauth_refresh_token (status, absolute_expires_at);

create index idx_oidc_signing_key_status_publish on sys_oidc_signing_key (status, publish_at);

create index idx_oidc_signing_key_jwks_remove on sys_oidc_signing_key (status, remove_from_jwks_at);

create index idx_oauth_audit_time on sys_oauth_audit_log (create_time);

create index idx_oauth_audit_client on sys_oauth_audit_log (client_id, create_time);

create index idx_oauth_audit_user on sys_oauth_audit_log (user_id, create_time);

create index idx_oauth_audit_event on sys_oauth_audit_log (event_type, result, create_time);

create index idx_oauth_audit_risk on sys_oauth_audit_log (risk_level, create_time);

create index idx_oauth_audit_archive_time on sys_oauth_audit_archive (create_time);

create index idx_oauth_audit_archive_event on sys_oauth_audit_archive (event_type, result, create_time);

insert into sys_oauth_scope values(1, 'openid', 'OpenID', 'identity', null, '["sub"]'::jsonb, 1, 0, '0', 'system', current_timestamp, 'system', current_timestamp, 'OIDC 必需身份范围');

insert into sys_oauth_scope values(2, 'profile', '基础资料', 'identity', null, '["name", "preferred_username", "picture", "updated_at"]'::jsonb, 1, 0, '0', 'system', current_timestamp, 'system', current_timestamp, 'OIDC Profile');

insert into sys_oauth_scope values(3, 'email', '邮箱', 'identity', null, '["email", "email_verified"]'::jsonb, 1, 1, '0', 'system', current_timestamp, 'system', current_timestamp, 'OIDC Email');

insert into sys_oauth_scope values(4, 'phone', '手机号', 'identity', null, '["phone_number", "phone_number_verified"]'::jsonb, 1, 1, '0', 'system', current_timestamp, 'system', current_timestamp, 'OIDC Phone');

insert into sys_oauth_scope values(5, 'roles', '角色', 'identity', null, '["roles"]'::jsonb, 1, 1, '0', 'system', current_timestamp, 'system', current_timestamp, '外部角色 Claim');

insert into sys_oauth_scope values(6, 'dept', '部门', 'identity', null, '["dept_id", "dept_name"]'::jsonb, 1, 1, '0', 'system', current_timestamp, 'system', current_timestamp, '外部部门 Claim');

insert into sys_oauth_scope values(7, 'offline_access', '离线访问', 'identity', null, '[]'::jsonb, 1, 1, '0', 'system', current_timestamp, 'system', current_timestamp, '允许签发 Refresh Token');
