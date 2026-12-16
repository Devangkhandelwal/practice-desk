-- Messages of one turn are inserted in the same transaction, so created_at
-- (transaction time) ties. A sequence gives a strict insertion order.
ALTER TABLE chat_messages ADD COLUMN seq bigserial;
