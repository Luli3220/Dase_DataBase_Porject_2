-- PostgreSQL 17 · 在新的 UTF-8 数据库中执行。整个脚本原子提交，不删除已有表。
BEGIN;
CREATE EXTENSION IF NOT EXISTS pg_trgm;

CREATE TABLE users (
    user_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    username varchar(32) NOT NULL UNIQUE CHECK (username ~ '^[a-z0-9_]{3,32}$'),
    nickname varchar(40) NOT NULL CHECK (nickname ~ '[^[:space:]　]'),
    password_hash text,
    is_sample boolean NOT NULL DEFAULT false,
    created_at timestamptz NOT NULL DEFAULT now(),
    -- 预留下划线开头的命名空间，避免用户占用导入账号。
    CHECK (is_sample = (left(username, 1) = '_')),
    CHECK ((is_sample AND password_hash IS NULL) OR
           (NOT is_sample AND password_hash IS NOT NULL AND length(password_hash) >= 60))
);

CREATE TABLE movies (
    movie_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    douban_id bigint NOT NULL UNIQUE CHECK (douban_id > 0),
    title varchar(200) NOT NULL CHECK (title ~ '[^[:space:]　]'),
    release_year smallint NOT NULL CHECK (release_year BETWEEN 1888 AND 2100),
    synopsis text NOT NULL CHECK (synopsis ~ '[^[:space:]　]'),
    douban_score numeric(3,1) NOT NULL CHECK (douban_score BETWEEN 0 AND 10),
    douban_votes integer NOT NULL CHECK (douban_votes >= 0),
    fetched_at timestamptz NOT NULL
);
CREATE INDEX movies_title_trgm ON movies USING gin (title gin_trgm_ops);

-- 署名按片保存。榜单不提供人物编号，同名导演不能据名字合并。
CREATE TABLE movie_directors (
    movie_id bigint REFERENCES movies ON DELETE CASCADE,
    position smallint CHECK (position > 0),
    name varchar(100) NOT NULL CHECK (name ~ '[^[:space:]　]'),
    PRIMARY KEY (movie_id, position)
);
CREATE TABLE tags (
    tag_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name varchar(40) NOT NULL UNIQUE CHECK (name = btrim(name) AND name ~ '[^[:space:]　]')
);
CREATE TABLE movie_tags (
    movie_id bigint REFERENCES movies ON DELETE CASCADE,
    tag_id bigint REFERENCES tags ON DELETE RESTRICT,
    PRIMARY KEY (movie_id, tag_id)
);
CREATE INDEX movie_tags_by_tag ON movie_tags (tag_id, movie_id);

-- 每个用户对同一电影可独立保存三类记录。删除其中之一不影响另两类。
CREATE TABLE marks (
    user_id bigint REFERENCES users ON DELETE CASCADE,
    movie_id bigint REFERENCES movies ON DELETE CASCADE,
    status varchar(10) NOT NULL CHECK (status IN ('want','watching','watched')),
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (user_id, movie_id)
);
CREATE INDEX marks_by_movie ON marks (movie_id);

CREATE TABLE ratings (
    user_id bigint REFERENCES users ON DELETE CASCADE,
    movie_id bigint REFERENCES movies ON DELETE CASCADE,
    stars smallint NOT NULL CHECK (stars BETWEEN 1 AND 5),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (user_id, movie_id),
    CHECK (updated_at >= created_at)
);
CREATE INDEX ratings_by_movie ON ratings (movie_id, stars);
CREATE INDEX ratings_by_author ON ratings (user_id, created_at DESC, movie_id DESC);

CREATE TABLE reviews (
    user_id bigint REFERENCES users ON DELETE CASCADE,
    movie_id bigint REFERENCES movies ON DELETE CASCADE,
    body varchar(500) NOT NULL CHECK (body ~ '[^[:space:]　]'),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (user_id, movie_id),
    CHECK (updated_at >= created_at)
);
CREATE INDEX reviews_by_movie ON reviews (movie_id, created_at DESC, user_id);
CREATE INDEX reviews_by_author ON reviews (user_id, created_at DESC, movie_id DESC);

CREATE TABLE review_likes (
    author_id bigint,
    movie_id bigint,
    voter_id bigint REFERENCES users ON DELETE CASCADE,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (author_id, movie_id, voter_id),
    FOREIGN KEY (author_id, movie_id) REFERENCES reviews (user_id, movie_id) ON DELETE CASCADE,
    CHECK (voter_id <> author_id)
);
CREATE INDEX likes_by_voter ON review_likes (voter_id);

CREATE TABLE follows (
    follower_id bigint REFERENCES users ON DELETE CASCADE,
    followee_id bigint REFERENCES users ON DELETE CASCADE,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (follower_id, followee_id),
    CHECK (follower_id <> followee_id)
);
CREATE INDEX follows_by_followee ON follows (followee_id, follower_id);

CREATE TABLE movie_lists (
    list_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    owner_id bigint NOT NULL REFERENCES users ON DELETE CASCADE,
    name varchar(80) NOT NULL CHECK (name ~ '[^[:space:]　]'),
    description varchar(500) NOT NULL DEFAULT '',
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX lists_by_owner ON movie_lists (owner_id, created_at DESC);

CREATE TABLE list_items (
    list_id bigint REFERENCES movie_lists ON DELETE CASCADE,
    movie_id bigint REFERENCES movies ON DELETE CASCADE,
    note varchar(300) NOT NULL DEFAULT '',
    added_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (list_id, movie_id)
);
CREATE INDEX items_by_movie ON list_items (movie_id);

CREATE FUNCTION touch_updated_at() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    NEW.updated_at := statement_timestamp();
    RETURN NEW;
END;
$$;

-- 评分与短评的发布时间 created_at 不可被 UPDATE 篡改，且更新时间不早于发布时间。
CREATE FUNCTION preserve_created_and_touch() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    NEW.created_at := OLD.created_at;
    NEW.updated_at := GREATEST(statement_timestamp(), OLD.created_at);
    RETURN NEW;
END;
$$;
CREATE TRIGGER touch_marks BEFORE UPDATE ON marks
    FOR EACH ROW EXECUTE FUNCTION touch_updated_at();
CREATE TRIGGER touch_ratings BEFORE UPDATE ON ratings
    FOR EACH ROW EXECUTE FUNCTION preserve_created_and_touch();
CREATE TRIGGER touch_reviews BEFORE UPDATE ON reviews
    FOR EACH ROW EXECUTE FUNCTION preserve_created_and_touch();

-- 不连接标签或短评，防止多对多连接将分数重复计算。展示时才四舍五入。
CREATE VIEW movie_stats AS
SELECT m.movie_id, avg(r.stars) AS avg_stars, count(r.stars) AS votes,
       count(*) FILTER (WHERE stars = 1) AS star1,
       count(*) FILTER (WHERE stars = 2) AS star2,
       count(*) FILTER (WHERE stars = 3) AS star3,
       count(*) FILTER (WHERE stars = 4) AS star4,
       count(*) FILTER (WHERE stars = 5) AS star5
FROM movies m LEFT JOIN ratings r USING (movie_id)
GROUP BY m.movie_id;

-- 使用 LATERAL 按命中电影局部聚合 ratings_by_movie，避免筛选单部影片时全表扫描 ratings。
CREATE VIEW movie_catalog AS
SELECT m.*,
       s.avg_stars,
       coalesce(s.votes, 0) AS votes,
       coalesce(s.star1, 0) AS star1,
       coalesce(s.star2, 0) AS star2,
       coalesce(s.star3, 0) AS star3,
       coalesce(s.star4, 0) AS star4,
       coalesce(s.star5, 0) AS star5,
       ARRAY(SELECT d.name FROM movie_directors d
             WHERE d.movie_id = m.movie_id ORDER BY d.position) AS directors,
       ARRAY(SELECT t.name FROM movie_tags mt JOIN tags t USING (tag_id)
             WHERE mt.movie_id = m.movie_id ORDER BY t.name) AS tags
FROM movies m
LEFT JOIN LATERAL (
    SELECT avg(r.stars) AS avg_stars,
           count(*) AS votes,
           count(*) FILTER (WHERE r.stars = 1) AS star1,
           count(*) FILTER (WHERE r.stars = 2) AS star2,
           count(*) FILTER (WHERE r.stars = 3) AS star3,
           count(*) FILTER (WHERE r.stars = 4) AS star4,
           count(*) FILTER (WHERE r.stars = 5) AS star5
    FROM ratings r
    WHERE r.movie_id = m.movie_id
) s ON true;

CREATE VIEW leaderboard AS
SELECT movie_id, row_number() OVER (ORDER BY avg_stars DESC, votes DESC, movie_id) AS place
FROM movie_stats WHERE votes > 0;

CREATE VIEW review_details AS
SELECT r.*, u.nickname, u.is_sample, s.stars,
       (SELECT count(*) FROM review_likes l
        WHERE (l.author_id,l.movie_id) = (r.user_id,r.movie_id)) AS likes
FROM reviews r JOIN users u USING (user_id)
LEFT JOIN ratings s USING (user_id,movie_id);

-- 动态展示当前仍存在的发布记录。编辑不刷屏，删除后立即消失。
-- 两支 body 列类型严格对齐为 varchar(500)，避免隐式强转包装 Subquery Scan 阻断谓词下推。
CREATE VIEW activities AS
SELECT user_id, movie_id, created_at, 'rating'::text AS kind, stars, NULL::varchar(500) AS body
FROM ratings
UNION ALL
SELECT user_id, movie_id, created_at, 'review'::text, NULL::smallint, body
FROM reviews;

COMMIT;
