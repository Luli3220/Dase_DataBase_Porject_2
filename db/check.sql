-- 只读验收。后两项预期均为零行，修改站内评分后可随时重跑。
BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
SELECT current_database(), current_setting('server_version') AS postgres;
SELECT cardinality(show_trgm('星际穿越')) AS chinese_trigrams;
SELECT (SELECT count(*) FROM movies) AS movies, (SELECT count(*) FROM movie_directors) AS director_credits,
       (SELECT count(*) FROM tags) AS tags,
       (SELECT count(*) FROM ratings) AS ratings, (SELECT count(*) FROM reviews) AS reviews,
       (SELECT count(*) FROM users WHERE is_sample) AS sample_accounts;

SELECT place, title, douban_score, round(avg_stars,2) AS local_stars, votes,
       star1,star2,star3,star4,star5
FROM movie_catalog JOIN leaderboard USING(movie_id)
ORDER BY place;

SELECT title FROM movie_catalog
WHERE cardinality(directors)=0 OR cardinality(tags)=0;

SELECT movie_id FROM movie_stats
WHERE votes <> star1+star2+star3+star4+star5
   OR (votes=0) <> (avg_stars IS NULL)
   OR avg_stars IS DISTINCT FROM
      (star1+2*star2+3*star3+4*star4+5*star5)::numeric / nullif(votes,0);
COMMIT;
