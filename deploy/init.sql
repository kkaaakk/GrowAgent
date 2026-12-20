\getenv password APP_PASSWORD
CREATE ROLE growagent LOGIN PASSWORD :'password';
ALTER DATABASE growagent OWNER TO growagent;
