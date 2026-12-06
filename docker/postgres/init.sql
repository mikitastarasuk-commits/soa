CREATE USER catalog   WITH PASSWORD 'catalog';
CREATE USER goals     WITH PASSWORD 'goals';
CREATE USER diary     WITH PASSWORD 'diary';
CREATE USER analytics WITH PASSWORD 'analytics';
CREATE USER incidents WITH PASSWORD 'incidents';

CREATE DATABASE catalog   OWNER catalog;
CREATE DATABASE goals     OWNER goals;
CREATE DATABASE diary     OWNER diary;
CREATE DATABASE analytics OWNER analytics;
CREATE DATABASE incidents OWNER incidents;

REVOKE ALL ON DATABASE catalog, goals, diary, analytics, incidents FROM PUBLIC;
