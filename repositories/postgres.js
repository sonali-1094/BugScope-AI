const { getPool } = require("../config/db");

function json(value) { return JSON.stringify(value ?? null); }

function tokenizeBugText(issue) {
  return String(`${issue.title || ""} ${issue.body || ""} ${(issue.labels || []).join(" ")}`)
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, " ")
    .trim()
    .split(/\s+/)
    .filter((word) => word.length > 2);
}

function bugSimilarity(left, right) {
  const leftTerms = tokenizeBugText(left);
  const rightTerms = tokenizeBugText(right);
  if (!leftTerms.length || !rightTerms.length) return 0;
  const leftVector = new Map();
  const rightVector = new Map();
  for (const term of leftTerms) leftVector.set(term, (leftVector.get(term) || 0) + 1);
  for (const term of rightTerms) rightVector.set(term, (rightVector.get(term) || 0) + 1);
  let dot = 0;
  for (const [term, count] of leftVector) dot += count * (rightVector.get(term) || 0);
  const leftMagnitude = Math.sqrt([...leftVector.values()].reduce((sum, count) => sum + count * count, 0));
  const rightMagnitude = Math.sqrt([...rightVector.values()].reduce((sum, count) => sum + count * count, 0));
  return dot / (leftMagnitude * rightMagnitude);
}

function familyName(issues) {
  const titles = issues.map((issue) => issue.title).filter(Boolean);
  if (!titles.length) return "Similar bugs";
  const words = titles[0].toLowerCase().replace(/[^a-z0-9]+/g, " ").trim().split(/\s+/).filter((word) => word.length > 2);
  const common = [...new Set(words)].filter((word) => titles.slice(1).every((title) => title.toLowerCase().includes(word)));
  return common.length ? common.slice(0, 3).join(" ") : titles[0].slice(0, 80);
}

async function persistNormalized(data) {
  if (!data || typeof data !== "object" || Array.isArray(data)) throw Object.assign(new Error("Normalized analysis must be an object"), { status: 400 });
  const repository = data.repository;
  const run = data.collection_run || {};
  for (const key of ["issues", "pull_requests", "commits", "changed_files", "relationships", "normalization_warnings"]) {
    if (data[key] !== undefined && !Array.isArray(data[key])) throw Object.assign(new Error(`Invalid ${key} collection`), { status: 400 });
  }
  if (!repository?.repository_key || repository.repository_key !== repository.repository_key.toLowerCase()) {
    throw Object.assign(new Error("Invalid repository identity"), { status: 400 });
  }
  const runId = run.run_id;
  if (!runId || run.repository_key !== repository.repository_key) {
    throw Object.assign(new Error("A matching collection run ID is required"), { status: 400 });
  }
  const pool = getPool();
  const client = await pool.connect();
  try {
    await client.query("BEGIN");
    await client.query(`INSERT INTO repositories(repository_key,owner,name,full_name,canonical_url,description,primary_language,visibility,is_private,default_branch,stars,forks,open_issues_count,source_system,source_endpoint,source_url)
      VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16)
      ON CONFLICT(repository_key) DO UPDATE SET full_name=EXCLUDED.full_name, canonical_url=COALESCE(EXCLUDED.canonical_url,repositories.canonical_url), description=COALESCE(EXCLUDED.description,repositories.description), primary_language=COALESCE(EXCLUDED.primary_language,repositories.primary_language), visibility=COALESCE(EXCLUDED.visibility,repositories.visibility), is_private=COALESCE(EXCLUDED.is_private,repositories.is_private), default_branch=COALESCE(EXCLUDED.default_branch,repositories.default_branch), stars=COALESCE(EXCLUDED.stars,repositories.stars), forks=COALESCE(EXCLUDED.forks,repositories.forks), open_issues_count=COALESCE(EXCLUDED.open_issues_count,repositories.open_issues_count), updated_at=now()`,
    [repository.repository_key, repository.owner, repository.name, repository.full_name, repository.canonical_url, repository.description, repository.primary_language, repository.visibility, repository.is_private, repository.default_branch, repository.stars, repository.forks, repository.open_issues_count, repository.source_system, repository.source_endpoint, repository.source_url]);

    const classifiedBugs = [];
    for (const issue of data.issues || []) {
      if (issue.repository_key !== repository.repository_key) throw Object.assign(new Error("Issue repository mismatch"), { status: 400 });
      const { rows } = await client.query(`INSERT INTO issues(entity_id,repository_key,number,title,body,state,source_created_at,closed_at,labels,author,comments,url,source_system,source_endpoint,source_url,last_seen_run_id)
        VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16)
        ON CONFLICT(repository_key,number) DO UPDATE SET entity_id=EXCLUDED.entity_id,title=COALESCE(EXCLUDED.title,issues.title),body=COALESCE(EXCLUDED.body,issues.body),state=COALESCE(EXCLUDED.state,issues.state),source_created_at=COALESCE(EXCLUDED.source_created_at,issues.source_created_at),closed_at=COALESCE(EXCLUDED.closed_at,issues.closed_at),labels=CASE WHEN cardinality(EXCLUDED.labels)>0 THEN EXCLUDED.labels ELSE issues.labels END,author=COALESCE(EXCLUDED.author,issues.author),comments=COALESCE(EXCLUDED.comments,issues.comments),url=COALESCE(EXCLUDED.url,issues.url),source_endpoint=EXCLUDED.source_endpoint,source_url=COALESCE(EXCLUDED.source_url,issues.source_url),last_seen_run_id=EXCLUDED.last_seen_run_id,updated_at=now() RETURNING id`,
      [issue.entity_id, issue.repository_key, issue.number, issue.title, issue.body, issue.state, issue.created_at, issue.closed_at, issue.labels, issue.author, issue.comments, issue.source_url, issue.source_system, issue.source_endpoint, issue.source_url, runId]);
      const isBug = (issue.labels || []).some((label) => ["bug", "type: bug"].includes(label.toLowerCase()));
      if (isBug) {
        const bugResult = await client.query(`INSERT INTO bugs(repository_key,number,title,body,labels,state,source_created_at,closed_at,url,issue_id)
          VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10) ON CONFLICT(repository_key,number) DO UPDATE SET title=COALESCE(EXCLUDED.title,bugs.title),body=COALESCE(EXCLUDED.body,bugs.body),labels=CASE WHEN cardinality(EXCLUDED.labels)>0 THEN EXCLUDED.labels ELSE bugs.labels END,state=COALESCE(EXCLUDED.state,bugs.state),source_created_at=COALESCE(EXCLUDED.source_created_at,bugs.source_created_at),closed_at=COALESCE(EXCLUDED.closed_at,bugs.closed_at),url=COALESCE(EXCLUDED.url,bugs.url),issue_id=EXCLUDED.issue_id,updated_at=now() RETURNING id`,
        [issue.repository_key, issue.number, issue.title, issue.body, issue.labels, issue.state, issue.created_at, issue.closed_at, issue.source_url, rows[0]?.id]);
        if (bugResult.rows[0]?.id) classifiedBugs.push({ issue, bugId: bugResult.rows[0].id });
      }
    }

    const neighbors = new Map();
    for (let leftIndex = 0; leftIndex < classifiedBugs.length; leftIndex += 1) {
      const left = classifiedBugs[leftIndex];
      for (let rightIndex = leftIndex + 1; rightIndex < classifiedBugs.length; rightIndex += 1) {
        const right = classifiedBugs[rightIndex];
        const score = bugSimilarity(left.issue, right.issue);
        if (score >= 0.35) {
          neighbors.set(left.bugId, [...(neighbors.get(left.bugId) || []), right]);
          neighbors.set(right.bugId, [...(neighbors.get(right.bugId) || []), left]);
        }
      }
    }

    const visited = new Set();
    for (const bug of classifiedBugs) {
      if (visited.has(bug.bugId)) continue;
      const group = [];
      const pending = [bug];
      while (pending.length) {
        const current = pending.pop();
        if (visited.has(current.bugId)) continue;
        visited.add(current.bugId);
        group.push(current);
        pending.push(...(neighbors.get(current.bugId) || []).filter((neighbor) => !visited.has(neighbor.bugId)));
      }
      if (group.length > 1) {
        const familyNameValue = familyName(group.map((item) => item.issue));
        let familyResult = await client.query(`SELECT id FROM bug_families WHERE repository_key=$1 AND name=$2`,
          [repository.repository_key, familyNameValue]);
        if (!familyResult.rows[0]?.id) {
          familyResult = await client.query(`INSERT INTO bug_families(repository_key,name,evolution_summary) VALUES($1,$2,$3) RETURNING id`,
            [repository.repository_key, familyNameValue, null]);
        }
        if (familyResult.rows[0]?.id) {
          for (const member of group) {
            await client.query(`INSERT INTO bug_family_members(repository_key,bug_family_id,bug_id) VALUES($1,$2,$3) ON CONFLICT(bug_family_id,bug_id) DO NOTHING`,
              [repository.repository_key, familyResult.rows[0].id, member.bugId]);
          }
        }
      }
      for (const similar of (neighbors.get(bug.bugId) || []).slice(0, 5)) {
        await client.query(`INSERT INTO similar_bugs(repository_key,bug_id,similar_bug_id) VALUES($1,$2,$3) ON CONFLICT(bug_id,similar_bug_id) DO NOTHING`,
          [repository.repository_key, bug.bugId, similar.bugId]);
        await client.query(`INSERT INTO similar_bugs(repository_key,bug_id,similar_bug_id) VALUES($1,$2,$3) ON CONFLICT(bug_id,similar_bug_id) DO NOTHING`,
          [repository.repository_key, similar.bugId, bug.bugId]);
      }
    }

    for (const pr of data.pull_requests || []) {
      if (pr.repository_key !== repository.repository_key) throw Object.assign(new Error("Pull request repository mismatch"), { status: 400 });
      await client.query(`INSERT INTO pull_requests(entity_id,repository_key,number,title,body,state,merged,merged_at,source_created_at,source_updated_at,author,commits_count,changed_files_count,source_system,source_endpoint,source_url,last_seen_run_id) VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16,$17) ON CONFLICT(repository_key,number) DO UPDATE SET entity_id=EXCLUDED.entity_id,title=COALESCE(EXCLUDED.title,pull_requests.title),body=COALESCE(EXCLUDED.body,pull_requests.body),state=COALESCE(EXCLUDED.state,pull_requests.state),merged=COALESCE(EXCLUDED.merged,pull_requests.merged),merged_at=COALESCE(EXCLUDED.merged_at,pull_requests.merged_at),source_created_at=COALESCE(EXCLUDED.source_created_at,pull_requests.source_created_at),source_updated_at=COALESCE(EXCLUDED.source_updated_at,pull_requests.source_updated_at),author=COALESCE(EXCLUDED.author,pull_requests.author),commits_count=COALESCE(EXCLUDED.commits_count,pull_requests.commits_count),changed_files_count=COALESCE(EXCLUDED.changed_files_count,pull_requests.changed_files_count),source_url=COALESCE(EXCLUDED.source_url,pull_requests.source_url),last_seen_run_id=EXCLUDED.last_seen_run_id,updated_at=now()`,
      [pr.entity_id,pr.repository_key,pr.number,pr.title,pr.body,pr.state,pr.merged,pr.merged_at,pr.created_at,pr.updated_at,pr.author,pr.commits_count,pr.changed_files_count,pr.source_system,pr.source_endpoint,pr.source_url,runId]);
    }
    for (const commit of data.commits || []) {
      if (commit.repository_key !== repository.repository_key) throw Object.assign(new Error("Commit repository mismatch"), { status: 400 });
      await client.query(`INSERT INTO commits(entity_id,repository_key,sha,message,author,authored_at,source_system,source_endpoints,source_url) VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9) ON CONFLICT(repository_key,sha) DO UPDATE SET entity_id=EXCLUDED.entity_id,message=COALESCE(EXCLUDED.message,commits.message),author=COALESCE(EXCLUDED.author,commits.author),authored_at=COALESCE(EXCLUDED.authored_at,commits.authored_at),source_endpoints=(SELECT ARRAY(SELECT DISTINCT unnest(commits.source_endpoints || EXCLUDED.source_endpoints))),source_url=COALESCE(EXCLUDED.source_url,commits.source_url),updated_at=now()`,
      [commit.entity_id,commit.repository_key,commit.sha.toLowerCase(),commit.message,commit.author,commit.authored_at,commit.source_system,commit.source_endpoints,commit.source_url]);
    }
    for (const file of data.changed_files || []) {
      if (file.repository_key !== repository.repository_key) throw Object.assign(new Error("Changed file repository mismatch"), { status: 400 });
      await client.query(`INSERT INTO changed_file_observations(entity_id,repository_key,source_entity_type,source_entity_id,source_commit_entity_id,source_pull_request_entity_id,path,status,additions,deletions,source_system,source_endpoint,source_url,last_seen_run_id) VALUES($1,$2,$3,$4,CASE WHEN $3='commit' THEN $4 END,CASE WHEN $3='pull_request' THEN $4 END,$5,$6,$7,$8,$9,$10,$11,$12) ON CONFLICT(repository_key,source_entity_type,source_entity_id,path) DO UPDATE SET status=COALESCE(EXCLUDED.status,changed_file_observations.status),additions=COALESCE(EXCLUDED.additions,changed_file_observations.additions),deletions=COALESCE(EXCLUDED.deletions,changed_file_observations.deletions),source_url=COALESCE(EXCLUDED.source_url,changed_file_observations.source_url),last_seen_run_id=EXCLUDED.last_seen_run_id,updated_at=now()`,
      [file.entity_id,file.repository_key,file.source_entity_type,file.source_entity_id,file.path,file.status,file.additions,file.deletions,file.source_system,file.source_endpoint,file.source_url,runId]);
    }
    for (const edge of data.relationships || []) {
      if (edge.repository_key !== repository.repository_key || !Array.isArray(edge.evidence) || edge.evidence.some((item) => !item || !["github_api","explicit_text","inference"].includes(item.kind))) throw Object.assign(new Error("Invalid relationship or evidence"), { status: 400 });
      if (edge.target_repository_key !== repository.repository_key) {
        const [owner = "", name = ""] = edge.target_repository_key.split("/");
        if (!owner || !name) throw Object.assign(new Error("Invalid relationship target repository"), { status: 400 });
        await client.query(`INSERT INTO repositories(repository_key,owner,name,full_name) VALUES($1,$2,$3,$4) ON CONFLICT(repository_key) DO NOTHING`,
          [edge.target_repository_key, owner, name, `${owner}/${name}`]);
      }
      await client.query(`INSERT INTO relationships(entity_id,repository_key,source_entity_type,source_entity_id,target_entity_type,target_entity_id,target_repository_key,relation_type,evidence,last_seen_run_id) VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9::jsonb,$10) ON CONFLICT(entity_id) DO UPDATE SET evidence=(SELECT jsonb_agg(DISTINCT item) FROM jsonb_array_elements(relationships.evidence || EXCLUDED.evidence) item),last_seen_run_id=EXCLUDED.last_seen_run_id,updated_at=now()`,
      [edge.entity_id,edge.repository_key,edge.source_entity_type,edge.source_entity_id,edge.target_entity_type,edge.target_entity_id,edge.target_repository_key,edge.relation_type,json(edge.evidence),runId]);
    }

    await client.query(`INSERT INTO collection_runs(repository_key,run_id,status,counts,stages,warnings,empty_results,failed_pull_requests,skipped_pull_requests,normalization_warnings,finished_at) VALUES($1,$2,$3,$4::jsonb,$5::jsonb,$6,$7,$8::jsonb,$9,$10,now()) ON CONFLICT(repository_key,run_id) DO UPDATE SET status=EXCLUDED.status,counts=EXCLUDED.counts,stages=EXCLUDED.stages,warnings=EXCLUDED.warnings,empty_results=EXCLUDED.empty_results,failed_pull_requests=EXCLUDED.failed_pull_requests,skipped_pull_requests=EXCLUDED.skipped_pull_requests,normalization_warnings=EXCLUDED.normalization_warnings,finished_at=now(),updated_at=now()`,
    [repository.repository_key,runId,run.status,json(run.counts),json(run.stages),run.warnings,run.empty_results,json(run.failed_pull_requests),run.skipped_pull_requests,data.normalization_warnings || []]);
    await client.query("COMMIT");
    return { repository_key: repository.repository_key, run_id: runId, persisted: true };
  } catch (error) {
    await client.query("ROLLBACK");
    throw error;
  } finally { client.release(); }
}

async function listBugs(repo) {
  const values = [];
  let where = "";
  if (repo) { values.push(repo); where = "WHERE r.full_name = $1"; }
  const { rows } = await getPool().query(`SELECT b.id::text AS "_id",0 AS "__v",b.number,b.title,COALESCE(b.body,'') AS body,b.labels,b.state,b.source_created_at AS "createdAt",b.closed_at AS "closedAt",b.url,r.full_name AS repo,'{}'::double precision[] AS embedding,'{}'::text[] AS "componentIds",b.fix_commit_shas AS "fixCommitShas",NULL::text AS "familyId",'{}'::text[] AS "similarBugIds",b.fix_effectiveness_score AS "fixEffectivenessScore",b.created_at AS "recordCreatedAt",b.updated_at AS "updatedAt" FROM bugs b JOIN repositories r USING(repository_key) ${where} ORDER BY b.source_created_at DESC NULLS LAST LIMIT 50`, values);
  return rows.map(formatBug);
}

function formatBug({ recordCreatedAt, ...bug }) {
  return { ...bug, createdAt: bug.createdAt || recordCreatedAt };
}

async function getRepositoryHistory(repo) {
  if (!repo || typeof repo !== "string" || !repo.trim()) {
    throw Object.assign(new Error("Repository name is required"), { status: 400 });
  }
  const repositoryKey = repo.trim().toLowerCase();
  const pool = getPool();

  const repoResult = await pool.query(
    `SELECT repository_key, owner, name, full_name, canonical_url, description, primary_language
     FROM repositories WHERE repository_key = $1`,
    [repositoryKey]
  );
  if (!repoResult.rows.length) {
    return null;
  }

  const [issuesRes, bugsRes, prsRes, commitsRes, filesRes, relsRes] = await Promise.all([
    pool.query(
      `SELECT entity_id, number, title, body, state, source_created_at AS created_at, closed_at, labels, author, comments, url AS html_url
       FROM issues WHERE repository_key = $1 ORDER BY source_created_at DESC NULLS LAST LIMIT 500`,
      [repositoryKey]
    ),
    pool.query(
      `SELECT number, embedding, fix_commit_shas, fix_effectiveness_score
       FROM bugs WHERE repository_key = $1`,
      [repositoryKey]
    ),
    pool.query(
      `SELECT entity_id, number, title, body AS description, state, merged, merged_at, source_created_at AS created_at, source_updated_at AS updated_at, author, commits_count, changed_files_count, source_url AS html_url
       FROM pull_requests WHERE repository_key = $1 ORDER BY source_created_at DESC NULLS LAST LIMIT 200`,
      [repositoryKey]
    ),
    pool.query(
      `SELECT entity_id, sha, message, author, authored_at AS date, source_url AS html_url
       FROM commits WHERE repository_key = $1 ORDER BY authored_at DESC NULLS LAST LIMIT 300`,
      [repositoryKey]
    ),
    pool.query(
      `SELECT source_entity_type, source_entity_id, path, status, additions, deletions
       FROM changed_file_observations WHERE repository_key = $1`,
      [repositoryKey]
    ),
    pool.query(
      `SELECT source_entity_type, source_entity_id, target_entity_type, target_entity_id, target_repository_key, relation_type, evidence
       FROM relationships WHERE repository_key = $1`,
      [repositoryKey]
    ),
  ]);

  const bugByNumber = new Map(bugsRes.rows.map((row) => [row.number, row]));
  const issues = issuesRes.rows.map((issue) => {
    const bugMeta = bugByNumber.get(issue.number);
    return {
      ...issue,
      issue_number: issue.number,
      embedding: bugMeta?.embedding || null,
      fix_commit_shas: bugMeta?.fix_commit_shas || [],
      fix_effectiveness_score: bugMeta?.fix_effectiveness_score ?? null,
    };
  });

  const filesBySource = new Map();
  for (const file of filesRes.rows) {
    const key = `${file.source_entity_type}:${file.source_entity_id}`;
    const list = filesBySource.get(key) || [];
    list.push({
      filename: file.path,
      status: file.status,
      additions: file.additions ?? 0,
      deletions: file.deletions ?? 0,
    });
    filesBySource.set(key, list);
  }

  const commits = commitsRes.rows.map((commit) => ({
    ...commit,
    changed_files: filesBySource.get(`commit:${commit.entity_id}`) || [],
  }));

  const prByEntityId = new Map(prsRes.rows.map((pr) => [pr.entity_id, pr]));
  const commitByEntityId = new Map(commits.map((commit) => [commit.entity_id, commit]));

  const relMap = new Map();
  for (const pr of prsRes.rows) {
    relMap.set(pr.entity_id, {
      repository: repoResult.rows[0].full_name,
      pull_request_number: pr.number,
      pull_request_title: pr.title,
      pull_request_state: pr.state,
      merged_at: pr.merged_at,
      commits: [],
      changed_files: (filesBySource.get(`pull_request:${pr.entity_id}`) || []).map((f) => f.filename),
      changed_file_details: filesBySource.get(`pull_request:${pr.entity_id}`) || [],
      issue_references: [],
    });
  }

  const issueNumberByEntityId = new Map(issuesRes.rows.map((issue) => [issue.entity_id, issue.number]));
  for (const edge of relsRes.rows) {
    if (edge.source_entity_type === "pull_request" && relMap.has(edge.source_entity_id)) {
      const entry = relMap.get(edge.source_entity_id);
      if (edge.relation_type === "pull_request_contains_commit") {
        const commit = commitByEntityId.get(edge.target_entity_id);
        if (commit) {
          entry.commits.push({
            commit_sha: commit.sha,
            message: commit.message,
            author: commit.author,
            date: commit.date,
            changed_files: commit.changed_files,
          });
        }
      } else if (edge.relation_type === "explicitly_references_issue") {
        const issueNumber = issueNumberByEntityId.get(edge.target_entity_id);
        if (issueNumber) {
          entry.issue_references.push({
            repository: edge.target_repository_key,
            issue_number: issueNumber,
            relationship: "explicit_closing_reference",
          });
        }
      }
    } else if (edge.source_entity_type === "commit" && edge.relation_type === "explicitly_references_issue") {
      const commit = commitByEntityId.get(edge.source_entity_id);
      const issueNumber = issueNumberByEntityId.get(edge.target_entity_id);
      if (commit && issueNumber) {
        commit.issue_references = commit.issue_references || [];
        commit.issue_references.push({
          repository: edge.target_repository_key,
          issue_number: issueNumber,
          relationship: "explicit_closing_reference",
          source_commit_sha: commit.sha,
        });
      }
    }
  }

  return {
    source: "postgresql",
    repository: repoResult.rows[0].full_name,
    repository_url: repoResult.rows[0].canonical_url,
    repository_details: repoResult.rows[0],
    issues,
    pull_requests: prsRes.rows,
    commits,
    relationships: [...relMap.values()],
  };
}

module.exports = { persistNormalized, listBugs, formatBug, bugSimilarity, familyName, getRepositoryHistory };
