'use strict';

const crypto = require('node:crypto');
const {readFileSync} = require('node:fs');
const http = require('node:http');
const grpc = require('@grpc/grpc-js');
const {connect, signers} = require('@hyperledger/fabric-gateway');
const {gateway: protos, msp} = require('@hyperledger/fabric-protos');

function required(name) {
  if (!process.env[name]) throw new Error('Missing environment variable: ' + name);
  return process.env[name];
}

const channel = required('FABRIC_CHANNEL');
const chaincode = required('FABRIC_CHAINCODE');
const token = required('NEXBLO_GATEWAY_TOKEN');
const envelopeSecret = required('FABRIC_ENVELOPE_SECRET');
if (token.length < 32 || envelopeSecret.length < 32 || token === envelopeSecret) {
  throw new Error('Set distinct Gateway and envelope secrets of at least 32 characters');
}
const identity = {
  mspId: required('FABRIC_MSP_ID'),
  credentials: readFileSync(required('FABRIC_CERT_FILE')),
};
const tlsHost = process.env.FABRIC_TLS_HOST;
const client = new grpc.Client(
  required('FABRIC_PEER_ENDPOINT'),
  grpc.credentials.createSsl(readFileSync(required('FABRIC_TLS_CA_FILE'))),
  tlsHost ? {'grpc.ssl_target_name_override': tlsHost} : {},
);
const signer = signers.newPrivateKeySigner(crypto.createPrivateKey(readFileSync(required('FABRIC_KEY_FILE'))));
const gateway = connect({client, identity, signer});
const contract = gateway.getNetwork(channel).getContract(chaincode);
const deadline = milliseconds => ({deadline: Date.now() + milliseconds});
const limit = 2_100_000;

function equal(a, b) {
  const left = Buffer.from(a);
  const right = Buffer.from(b);
  return left.length === right.length && crypto.timingSafeEqual(left, right);
}

function sealEnvelope(txId, envelope) {
  return crypto.createHmac('sha256', envelopeSecret)
    .update(JSON.stringify([channel, identity.mspId, txId, envelope])).digest('hex');
}

function makeCommit(txId) {
  const serializedIdentity = new msp.SerializedIdentity();
  serializedIdentity.setMspid(identity.mspId);
  serializedIdentity.setIdBytes(identity.credentials);
  const request = new protos.CommitStatusRequest();
  request.setChannelId(channel);
  request.setTransactionId(txId);
  request.setIdentity(serializedIdentity.serializeBinary());
  const signedRequest = new protos.SignedCommitStatusRequest();
  signedRequest.setRequest(request.serializeBinary());
  return gateway.newCommit(signedRequest.serializeBinary());
}

function send(res, status, data) {
  res.writeHead(status, {'content-type': 'application/json', 'cache-control': 'no-store'});
  res.end(JSON.stringify(data));
}

async function readBody(req) {
  const parts = [];
  let size = 0;
  for await (const chunk of req) {
    size += chunk.length;
    if (size > limit) throw new Error('Request too large');
    parts.push(chunk);
  }
  return JSON.parse(Buffer.concat(parts).toString('utf8'));
}

function receipt(status) {
  return {
    channel,
    transactionId: status.transactionId,
    blockNumber: status.blockNumber.toString(),
    code: status.code,
    successful: status.successful,
  };
}

async function deliver(txId, envelope) {
  const commit = makeCommit(txId);
  try {
    // Recover the existing receipt before retrying an ambiguous submission.
    return receipt(await commit.getStatus(deadline(2500)));
  } catch (error) {
    if (![grpc.status.DEADLINE_EXCEEDED, grpc.status.NOT_FOUND].includes(error.code)) throw error;
  }
  const transaction = gateway.newTransaction(Buffer.from(envelope, 'base64'));
  if (transaction.getTransactionId() !== txId) throw new Error('Transaction ID mismatch');
  try {
    await transaction.submit(deadline(5000));
  } catch {
    // An unsuccessful RPC can still have reached the ordering service.
  }
  return receipt(await commit.getStatus(deadline(8500)));
}

const server = http.createServer(async (req, res) => {
  if (!equal(req.headers.authorization || '', 'Bearer ' + token)) {
    send(res, 401, {error: 'unauthorized'});
    return;
  }
  if (req.method !== 'POST' || !['/prepare', '/deliver', '/verify'].includes(req.url)) {
    send(res, 404, {error: 'not_found'});
    return;
  }
  let body;
  try {
    body = await readBody(req);
    if (!body || typeof body !== 'object' || Array.isArray(body)) throw new Error();
  } catch {
    if (!res.destroyed) send(res, 400, {error: 'invalid_body'});
    return;
  }
  try {
    if (req.url === '/prepare') {
      if (!body.event || typeof body.event !== 'object') {
        send(res, 400, {error: 'invalid_event'});
        return;
      }
      const proposal = contract.newProposal('RecordEvent', {arguments: [JSON.stringify(body.event)]});
      const transaction = await proposal.endorse(deadline(8000));
      const txId = transaction.getTransactionId();
      const envelope = Buffer.from(transaction.getBytes()).toString('base64');
      send(res, 200, {channel, transactionId: txId, envelope, seal: sealEnvelope(txId, envelope)});
      return;
    }
    if (req.url === '/verify') {
      const {eventId, transactionId} = body;
      if (typeof eventId !== 'string' || !/^[a-f0-9]{8}-[a-f0-9]{4}-4[a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}$/.test(eventId)
          || typeof transactionId !== 'string' || !/^[a-f0-9]{64}$/.test(transactionId)) {
        send(res, 400, {error: 'invalid_reference'});
        return;
      }
      const [status, data] = await Promise.all([
        makeCommit(transactionId).getStatus(deadline(5000)),
        contract.newProposal('GetEvent', {arguments: [eventId]}).evaluate(deadline(5000)),
      ]);
      const json = Buffer.from(data).toString('utf8');
      const event = json ? JSON.parse(json) : null;
      const result = {...receipt(status), event};
      if (body.certificateStatus === true && status.successful && event?.eventType === 'quality_certificate_recorded') {
        const certificate = await contract.newProposal('GetCertificateStatus', {arguments: [eventId]}).evaluate(deadline(5000));
        result.certificateStatus = JSON.parse(Buffer.from(certificate).toString('utf8'));
      }
      send(res, 200, result);
      return;
    }
    const {transactionId, envelope, seal} = body;
    if (typeof transactionId !== 'string' || !/^[a-f0-9]{64}$/.test(transactionId)
        || typeof envelope !== 'string' || typeof seal !== 'string'
        || !equal(seal, sealEnvelope(transactionId, envelope))) {
      send(res, 400, {error: 'invalid_envelope'});
      return;
    }
    send(res, 200, await deliver(transactionId, envelope));
  } catch (error) {
    console.error('Gateway call failed:', error.name, error.code);
    send(res, 503, {error: 'gateway_outcome_unconfirmed'});
  }
});
server.requestTimeout = 30_000;
server.listen(Number(process.env.PORT || 8765), '127.0.0.1');
for (const signal of ['SIGTERM', 'SIGINT']) {
  process.once(signal, () => server.close(() => { gateway.close(); client.close(); }));
}
