'use strict';

const {Contract} = require('fabric-contract-api');
const EVENT_TYPES = new Set([
  'quality_certificate_recorded', 'harvest_recorded', 'receipt_and_freezing_recorded', 'dispatch_recorded',
]);
const MOVEMENT_TYPES = new Set(['receipt_recorded', 'dispatch_recorded']);

class LotEvidence extends Contract {
  async RecordEvent(ctx, json) {
    const event = JSON.parse(json);
    const {schemaVersion, eventId, eventType, lotId, recordedAt} = event ?? {};
    const uuid = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/;
    const digest = /^[0-9a-f]{64}$/;
    const transformation = schemaVersion === 3 && eventType === 'transformation_recorded';
    const hashField = schemaVersion === 1 && EVENT_TYPES.has(eventType) ? 'certificateSha256'
      : schemaVersion === 2 && MOVEMENT_TYPES.has(eventType) ? 'movementSha256' : null;
    if (
      (!hashField && !transformation)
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
      || Object.keys(event).length !== 6
    ) throw new Error('Invalid lot evidence event');
    const issuer = ctx.clientIdentity.getMSPID();
    const key = ctx.stub.createCompositeKey('lotEvidence', [eventId]);
    if ((await ctx.stub.getState(key)).length) throw new Error('Event ID already registered');
    // The read above also makes concurrent registrations contend during MVCC validation.
    const evidence = transformation ? {inputLotIds: event.inputLotIds} : {[hashField]: event[hashField]};
    const stored = {schemaVersion, eventId, eventType, lotId, recordedAt, ...evidence, issuer};
    await ctx.stub.putState(key, Buffer.from(JSON.stringify(stored)));
  }

  async GetEvent(ctx, eventId) {
    const key = ctx.stub.createCompositeKey('lotEvidence', [eventId]);
    const record = await ctx.stub.getState(key);
    return record.toString('utf8');
  }
}

module.exports.contracts = [LotEvidence];
