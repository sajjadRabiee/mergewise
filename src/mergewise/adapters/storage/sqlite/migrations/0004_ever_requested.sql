-- A change request where I was a requested reviewer at some point (GitHub drops a reviewer from the request list
-- once they review; a re-review of a later push needs to know I was asked).
ALTER TABLE change_requests ADD COLUMN ever_requested INTEGER NOT NULL DEFAULT 0;
UPDATE change_requests SET ever_requested = 1 WHERE i_am_reviewer = 1;
