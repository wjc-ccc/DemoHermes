-- 技能版本只用于备份和恢复。启动不读这张表。
CREATE TABLE skill_versions (
 name TEXT NOT NULL,
 source TEXT NOT NULL CHECK(source IN ('user','system')),
 revision INTEGER NOT NULL CHECK(revision>=1),
 description TEXT NOT NULL,
 body TEXT NOT NULL,
 content_hash TEXT NOT NULL,
 created_at INTEGER NOT NULL,
 PRIMARY KEY (name, revision)
);
