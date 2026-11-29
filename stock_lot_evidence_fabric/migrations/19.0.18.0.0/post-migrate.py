def migrate(cr, version):
    cr.execute("""
        UPDATE stock_nexblo_label_print_log AS attempt
           SET retry_batch_id = batch.id
          FROM stock_nexblo_retry_batch AS batch
          CROSS JOIN LATERAL jsonb_array_elements(batch.attempts) AS entry(value)
         WHERE attempt.id = (entry.value ->> 'id')::integer
           AND attempt.retry_batch_id IS NULL
    """)
