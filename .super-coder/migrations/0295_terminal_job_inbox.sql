-- Retain the launching seat's delivery choice through supervisor exit and recovery.
ALTER TABLE runs ADD COLUMN inbox_only INTEGER NOT NULL DEFAULT 0
    CHECK (inbox_only IN (0,1) AND (inbox_only = 0 OR kind IN ('job','probe')));
