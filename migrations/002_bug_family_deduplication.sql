CREATE UNIQUE INDEX IF NOT EXISTS bug_families_repository_name_unique
  ON bug_families(repository_key, name);
