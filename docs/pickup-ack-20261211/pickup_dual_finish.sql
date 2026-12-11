CREATE OR REPLACE FUNCTION ops_private.pickup_dual_finish(p_job uuid, p_worker text, p_status text)
 RETURNS boolean
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO 'pg_catalog'
AS $function$
DECLARE j public.data_source_jobs;d ops_private.pickup_dual_publications;wait_seconds integer;
BEGIN
 IF p_status IS NULL OR p_status NOT IN('SUCCEEDED','FAILED','CANCELLED') THEN RAISE EXCEPTION 'Invalid finish status';END IF;
 SELECT * INTO j FROM public.data_source_jobs WHERE id=p_job AND worker_id=p_worker AND status IN('RUNNING','CANCEL_REQUESTED') FOR UPDATE;
 IF NOT FOUND OR j.source_id<>'pickup_inventory' OR p_status='CANCELLED' OR j.status='CANCEL_REQUESTED' THEN RETURN ops_private.pickup_dual_finish_legacy(p_job,p_worker,p_status);END IF;
 SELECT * INTO d FROM ops_private.pickup_dual_publications WHERE job_id=p_job;
 IF NOT FOUND THEN
  IF p_status='SUCCEEDED' THEN RAISE EXCEPTION 'Pickup source receipt required' USING ERRCODE='55000';END IF;
  RETURN ops_private.pickup_dual_finish_legacy(p_job,p_worker,p_status);
 END IF;
 IF d.state='complete' AND d.cloudflare_at IS NOT NULL THEN RETURN ops_private.pickup_dual_finish_legacy(p_job,p_worker,'SUCCEEDED');END IF;
 wait_seconds:=60; -- Receipt polling: bounded staging is not a failed business attempt.
 UPDATE public.data_source_jobs SET status='QUEUED',phase='queued',worker_id=NULL,lease_until=NULL,started_at=NULL,finished_at=NULL,
 retry_count=retry_count+1,retry_not_before=clock_timestamp()+make_interval(secs=>wait_seconds),
 message='Supabase đã nhận; Cloudflare đang chờ xác nhận. Giữ nguyên lần ghi để thử lại.',
 events=coalesce(events,'[]'::jsonb)||jsonb_build_array(jsonb_build_object('at',clock_timestamp(),'message','Dual write pending','publication',d.request_id,'reason','cloudflare_pending'))
 WHERE id=p_job;
 RETURN true;
END $function$
