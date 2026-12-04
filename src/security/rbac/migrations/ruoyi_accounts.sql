-- The upstream protocol keeps its numeric keys. Domain consumers see UUIDs.
ALTER TABLE ruoyi.sys_user ALTER email TYPE varchar(320), ALTER nick_name TYPE varchar(160),
 ALTER user_name TYPE varchar(36), ALTER password TYPE text, ALTER nick_name DROP NOT NULL,
 ALTER create_time TYPE timestamptz, ALTER update_time TYPE timestamptz, ALTER create_by TYPE varchar(128), ALTER update_by TYPE varchar(128),
 ADD COLUMN ms_email_normalized varchar(320) UNIQUE,
 ADD COLUMN ms_status text NOT NULL DEFAULT 'pending_email'
   CHECK (ms_status IN ('pending_email','pending_approval','active','disabled','password_reset_required')),
 ADD COLUMN ms_verified_at timestamptz,
 ADD COLUMN ms_failed_logins int NOT NULL DEFAULT 0,
 ADD COLUMN ms_locked_until timestamptz
-- next
ALTER SEQUENCE ruoyi.sys_user_user_id_seq RESTART WITH 100
-- next
ALTER SEQUENCE ruoyi.sys_role_role_id_seq RESTART WITH 100
-- next
ALTER TABLE ruoyi.sys_role ALTER role_name TYPE varchar(160), ALTER remark TYPE text,
 ALTER role_sort SET DEFAULT 0, ALTER status SET DEFAULT '0', ALTER create_time TYPE timestamptz,
 ALTER update_time TYPE timestamptz, ALTER create_by TYPE varchar(128), ALTER update_by TYPE varchar(128),
 ADD COLUMN ms_id uuid NOT NULL DEFAULT gen_random_uuid() UNIQUE,
 ADD COLUMN ms_system boolean NOT NULL DEFAULT false, ADD UNIQUE(role_key),
 ADD COLUMN ms_deleted boolean NOT NULL DEFAULT false
-- next
ALTER TABLE ruoyi.sys_user_role ADD COLUMN ms_id uuid NOT NULL DEFAULT gen_random_uuid() UNIQUE,
 ADD COLUMN assigned_by uuid, ADD COLUMN assigned_at timestamptz NOT NULL DEFAULT now(),
 ADD FOREIGN KEY(user_id) REFERENCES ruoyi.sys_user ON DELETE CASCADE,
 ADD FOREIGN KEY(role_id) REFERENCES ruoyi.sys_role ON DELETE CASCADE
-- next
ALTER TABLE ruoyi.sys_role_menu ADD COLUMN ms_id uuid NOT NULL DEFAULT gen_random_uuid() UNIQUE,
 ADD COLUMN assigned_at timestamptz NOT NULL DEFAULT now(),
 ADD FOREIGN KEY(role_id) REFERENCES ruoyi.sys_role ON DELETE CASCADE,
 ADD FOREIGN KEY(menu_id) REFERENCES ruoyi.sys_menu ON DELETE CASCADE
-- next
CREATE UNIQUE INDEX ms_capability ON ruoyi.sys_menu(perms) WHERE menu_type='F'
-- next
SELECT setval('ruoyi.sys_oauth_scope_scope_pk_seq', (SELECT max(scope_pk) FROM ruoyi.sys_oauth_scope))
-- next
CREATE TABLE ruoyi.ms_email_token (LIKE public.iam_email_tokens INCLUDING DEFAULTS INCLUDING INDEXES)
-- next
CREATE VIEW ruoyi.iam_email_tokens AS SELECT legacy_id AS id,user_id,purpose,digest,
 expires_at,used_at,create_time,update_time,created_at,updated_at,is_deleted FROM ruoyi.ms_email_token
-- next
CREATE TABLE ruoyi.ms_cutover (
 id bigint PRIMARY KEY DEFAULT public.marketscout_snowflake_id(),
 completed_at timestamptz NOT NULL DEFAULT now(), singleton boolean UNIQUE NOT NULL DEFAULT true CHECK(singleton)
)
-- next
CREATE TABLE ruoyi.ms_previous_sessions (
 id bigint PRIMARY KEY DEFAULT public.marketscout_snowflake_id(),
 session_id uuid NOT NULL UNIQUE, subject_id uuid NOT NULL, auth_version bigint NOT NULL
)
-- next
CREATE VIEW ruoyi.iam_users AS
 SELECT s.subject_id::uuid AS id, u.email, u.ms_email_normalized AS email_normalized,
 u.password AS password_hash, u.nick_name AS display_name, u.ms_status AS status,
 u.ms_verified_at AS email_verified_at,s.auth_version AS authz_version,
 u.ms_failed_logins AS failed_login_count,u.ms_locked_until AS locked_until,u.create_time,u.update_time,
 u.create_by AS created_at,u.update_by AS updated_at,(u.del_flag='2') AS is_deleted
 FROM ruoyi.sys_user u JOIN ruoyi.sys_identity_subject s USING(user_id)
-- next
CREATE FUNCTION ruoyi.write_business_user() RETURNS trigger LANGUAGE plpgsql SET search_path=ruoyi,pg_catalog AS $$
DECLARE native_id bigint;
BEGIN
 IF TG_OP='INSERT' THEN
   NEW.id := coalesce(NEW.id,gen_random_uuid());
   INSERT INTO sys_user(user_name,nick_name,email,password,status,ms_email_normalized,ms_status,
     ms_verified_at,ms_failed_logins,ms_locked_until,create_time,update_time,create_by,update_by,del_flag,pwd_update_date)
   VALUES(NEW.id::text,NEW.display_name,NEW.email,NEW.password_hash,
     CASE WHEN NEW.status IN ('active','pending_approval') THEN '0' ELSE '1' END,
     NEW.email_normalized,NEW.status,NEW.email_verified_at,coalesce(NEW.failed_login_count,0),NEW.locked_until,
     coalesce(NEW.create_time,now()),coalesce(NEW.update_time,now()),NEW.created_at,NEW.updated_at,
     CASE WHEN NEW.is_deleted THEN '2' ELSE '0' END,now()) RETURNING user_id INTO native_id;
   INSERT INTO sys_identity_subject(user_id,subject_id,auth_version,create_time)
     VALUES(native_id,NEW.id::text,coalesce(NEW.authz_version,1),now());
 ELSE
   SELECT user_id INTO STRICT native_id FROM sys_identity_subject WHERE subject_id=OLD.id::text;
   UPDATE sys_user SET nick_name=NEW.display_name,email=NEW.email,
     ms_email_normalized=NEW.email_normalized,password=NEW.password_hash,ms_status=NEW.status,
     status=CASE WHEN NEW.status IN ('active','pending_approval') THEN '0' ELSE '1' END,
     ms_verified_at=NEW.email_verified_at,ms_failed_logins=NEW.failed_login_count,ms_locked_until=NEW.locked_until,
     update_time=now(),update_by=NEW.updated_at,del_flag=CASE WHEN NEW.is_deleted THEN '2' ELSE '0' END,
     pwd_update_date=CASE WHEN NEW.password_hash IS DISTINCT FROM OLD.password_hash THEN now() ELSE pwd_update_date END
     WHERE user_id=native_id;
   IF NEW.authz_version IS DISTINCT FROM OLD.authz_version THEN
     UPDATE sys_identity_subject SET auth_version=auth_version+1,update_time=now() WHERE user_id=native_id;
   END IF;
 END IF;
 RETURN NEW;
END $$
-- next
CREATE TRIGGER ms_user_write INSTEAD OF INSERT OR UPDATE ON ruoyi.iam_users
 FOR EACH ROW EXECUTE FUNCTION ruoyi.write_business_user()
-- next
CREATE VIEW ruoyi.iam_roles AS SELECT ms_id AS id,role_key AS code,role_name AS name,remark AS description,
 ms_system AS is_system,create_time,update_time,create_by AS created_at,update_by AS updated_at,ms_deleted AS is_deleted
 FROM ruoyi.sys_role
-- next
CREATE VIEW ruoyi.iam_user_roles AS SELECT a.ms_id AS id,s.subject_id::uuid AS user_id,r.ms_id AS role_id,
 a.assigned_by,a.assigned_at,a.assigned_at AS create_time,a.assigned_at AS update_time,
 a.assigned_by::text AS created_at,a.assigned_by::text AS updated_at,false AS is_deleted
 FROM ruoyi.sys_user_role a JOIN ruoyi.sys_identity_subject s USING(user_id) JOIN ruoyi.sys_role r USING(role_id)
-- next
CREATE VIEW ruoyi.iam_role_permissions AS
 SELECT a.ms_id AS id,r.ms_id AS role_id,p.id AS permission_id,a.assigned_at AS create_time,
 a.assigned_at AS update_time,NULL::text AS created_at,NULL::text AS updated_at,false AS is_deleted
 FROM ruoyi.sys_role_menu a JOIN ruoyi.sys_role r USING(role_id) JOIN ruoyi.sys_menu m USING(menu_id)
 JOIN marketscout_compat.iam_permissions p ON p.code=m.perms WHERE m.menu_type='F' AND m.status='0'
-- next
CREATE FUNCTION ruoyi.write_membership() RETURNS trigger LANGUAGE plpgsql SET search_path=ruoyi,pg_catalog AS $$
BEGIN
 IF TG_OP='DELETE' THEN
   IF TG_TABLE_NAME='iam_user_roles' THEN DELETE FROM sys_user_role WHERE ms_id=OLD.id;
   ELSE DELETE FROM sys_role_menu WHERE ms_id=OLD.id; END IF;
   RETURN OLD;
 END IF;
 NEW.id := coalesce(NEW.id,gen_random_uuid());
 IF TG_TABLE_NAME='iam_user_roles' THEN
   INSERT INTO sys_user_role(ms_id,user_id,role_id,assigned_by,assigned_at)
   VALUES(NEW.id,(SELECT user_id FROM sys_identity_subject WHERE subject_id=NEW.user_id::text),
     (SELECT role_id FROM sys_role WHERE ms_id=NEW.role_id),NEW.assigned_by,coalesce(NEW.assigned_at,now()));
 ELSE
   INSERT INTO sys_role_menu(ms_id,role_id,menu_id)
   VALUES(NEW.id,(SELECT role_id FROM sys_role WHERE ms_id=NEW.role_id),
     (SELECT m.menu_id FROM sys_menu m JOIN marketscout_compat.iam_permissions p ON p.code=m.perms
       WHERE p.id=NEW.permission_id AND m.menu_type='F'));
 END IF;
 RETURN NEW;
END $$
-- next
CREATE TRIGGER ms_user_role_write INSTEAD OF INSERT OR DELETE ON ruoyi.iam_user_roles
 FOR EACH ROW EXECUTE FUNCTION ruoyi.write_membership()
-- next
CREATE TRIGGER ms_role_permission_write INSTEAD OF INSERT OR DELETE ON ruoyi.iam_role_permissions
 FOR EACH ROW EXECUTE FUNCTION ruoyi.write_membership()
-- next
CREATE VIEW ruoyi.iam_sessions AS SELECT sid::uuid AS id,subject_id::uuid AS user_id,NULL::text AS user_agent,
 ip_address,absolute_expires_at,last_seen_at AS last_activity_at,
 CASE WHEN status='active' THEN revoked_at ELSE coalesce(revoked_at,last_seen_at) END AS revoked_at,
 revoke_reason AS revocation_reason,create_time,last_seen_at AS update_time,
 NULL::text AS created_at,NULL::text AS updated_at,false AS is_deleted FROM ruoyi.sys_sso_session
-- next
CREATE FUNCTION ruoyi.revoke_business_session() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 UPDATE ruoyi.sys_sso_session SET status='revoked',revoked_at=NEW.revoked_at,revoke_reason=NEW.revocation_reason
 WHERE sid=OLD.id::text AND status='active' AND NEW.revoked_at IS NOT NULL;
 RETURN NEW;
END $$
-- next
CREATE TRIGGER ms_session_revoke INSTEAD OF UPDATE ON ruoyi.iam_sessions
 FOR EACH ROW EXECUTE FUNCTION ruoyi.revoke_business_session()
