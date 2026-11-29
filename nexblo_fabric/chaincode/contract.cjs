'use strict';

const {Contract} = require('fabric-contract-api');
const EVENT_TYPES = new Set([
  'quality_certificate_recorded', 'harvest_recorded', 'receipt_and_freezing_recorded', 'dispatch_recorded',
]);
const MOVEMENT_TYPES = new Set(['receipt_recorded', 'dispatch_recorded']);
const QUALITY_TYPES = new Set([
  'receipt_temperature_recorded', 'receipt_inspection_recorded', 'dispatch_temperature_recorded',
]);

class LotEvidence extends Contract {
  async RecordEvent(ctx, json) {
    const event = JSON.parse(json);
    const {schemaVersion, eventId, eventType, lotId, recordedAt} = event ?? {};
    const uuid = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/;
    const digest = /^[0-9a-f]{64}$/;
    const transformation = schemaVersion === 3 && eventType === 'transformation_recorded';
    const certificate = schemaVersion === 5 && eventType === 'quality_certificate_recorded';
    const revocation = schemaVersion === 5 && eventType === 'certificate_revoked';
    const hashField = schemaVersion === 1 && EVENT_TYPES.has(eventType) ? 'certificateSha256'
      : schemaVersion === 2 && MOVEMENT_TYPES.has(eventType) ? 'movementSha256'
      : schemaVersion === 4 && QUALITY_TYPES.has(eventType) ? 'qualitySha256'
      : certificate ? 'certificateSha256' : null;
    if (
      (!hashField && !transformation && !revocation)
      || typeof eventId !== 'string' || !uuid.test(eventId)
      || typeof lotId !== 'string' || !digest.test(lotId)
      || (hashField && (typeof event[hashField] !== 'string' || !digest.test(event[hashField])))
      || (transformation && (
        !Array.isArray(event.inputLotIds) || !event.inputLotIds.length
        || !event.inputLotIds.every((id, i, ids) => (
          typeof id === 'string' && digest.test(id) && id !== lotId && (i === 0 || ids[i - 1] < id)
        ))
      ))
      || typeof recordedAt !== 'string' || !/^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$/.test(recordedAt)
      || Number.isNaN(Date.parse(recordedAt))
      || (certificate && (
        typeof event.validUntil !== 'string' || !/^\d{4}-\d\d-\d\d$/.test(event.validUntil)
        || Number.isNaN(Date.parse(event.validUntil))
        || new Date(event.validUntil).toISOString().slice(0, 10) !== event.validUntil
      ))
      || (revocation && (typeof event.certificateEventId !== 'string' || !uuid.test(event.certificateEventId)))
      || Object.keys(event).length !== (certificate ? 7 : 6)
    ) throw new Error('Invalid lot evidence event');
    const issuer = ctx.clientIdentity.getMSPID();
    const key = ctx.stub.createCompositeKey('lotEvidence', [eventId]);
    if ((await ctx.stub.getState(key)).length) throw new Error('Event ID already registered');
    // The read above also makes concurrent registrations contend during MVCC validation.
    let evidence = transformation ? {inputLotIds: event.inputLotIds} : {[hashField]: event[hashField]};
    if (certificate) evidence.validUntil = event.validUntil;
    if (revocation) {
      const original = await this.GetEvent(ctx, event.certificateEventId);
      const issued = original ? JSON.parse(original) : null;
      if (issued?.eventType !== 'quality_certificate_recorded' || issued.issuer !== issuer || issued.lotId !== lotId) {
        throw new Error('Only the certificate issuer may revoke it for the recorded lot');
      }
      const statusKey = ctx.stub.createCompositeKey('certificateRevocation', [event.certificateEventId]);
      if ((await ctx.stub.getState(statusKey)).length) throw new Error('Certificate already revoked');
      await ctx.stub.putState(statusKey, Buffer.from(eventId));
      evidence = {certificateEventId: event.certificateEventId};
    }
    const stored = {schemaVersion, eventId, eventType, lotId, recordedAt, ...evidence, issuer};
    await ctx.stub.putState(key, Buffer.from(JSON.stringify(stored)));
  }

  async GetEvent(ctx, eventId) {
    const key = ctx.stub.createCompositeKey('lotEvidence', [eventId]);
    const record = await ctx.stub.getState(key);
    return record.toString('utf8');
  }

  async GetCertificateStatus(ctx, eventId) {
    const original = await this.GetEvent(ctx, eventId);
    const issued = original ? JSON.parse(original) : null;
    if (issued?.eventType !== 'quality_certificate_recorded') throw new Error('Certificate not found');
    const key = ctx.stub.createCompositeKey('certificateRevocation', [eventId]);
    const revoked = await ctx.stub.getState(key);
    return JSON.stringify({validUntil: issued.validUntil || null, revoked: revoked.length > 0});
  }
}

module.exports.contracts = [LotEvidence];
