// Protect one secret with Touch ID, for kk vps (klokast-dev/README.md#touch-id). It needs macOS 26 or later.
//
//   seal LABEL   standard input: the secret.          Standard output: the protected secret, as JSON.
//   open LABEL   standard input: the protected secret. Standard output: the secret.
//
// The Secure Enclave makes an ML-KEM-1024 key that works only on this Mac and only with a fingerprint that is
// enrolled now. "enclaveKey" is this key, encrypted by the Secure Enclave: it is of no use elsewhere. The secret
// is encrypted with AES-256-GCM, with a new key that only the Secure Enclave can recover. LABEL is authenticated:
// the protected secret of one label does not open with another one.
import CryptoKit
import Foundation
import LocalAuthentication
import Security

struct Protected: Codable {
    let enclaveKey: Data
    let encapsulated: Data
    let sealed: Data
}

struct Failure: Error, CustomStringConvertible {
    let description: String
}

func seal(_ secret: Data, label: String) throws -> Protected {
    var failure: Unmanaged<CFError>?
    guard let access = SecAccessControlCreateWithFlags(
        nil, kSecAttrAccessibleWhenUnlockedThisDeviceOnly, [.privateKeyUsage, .biometryCurrentSet], &failure)
    else {
        throw Failure(description: "macOS refused the Touch ID rule: \(String(describing: failure?.takeRetainedValue()))")
    }
    let key = try SecureEnclave.MLKEM1024.PrivateKey(accessControl: access, authenticationContext: LAContext())
    let result = try key.publicKey.encapsulate()
    let box = try AES.GCM.seal(secret, using: result.sharedSecret, authenticating: Data(label.utf8))
    guard let sealed = box.combined else {
        throw Failure(description: "AES-GCM gave no combined data")
    }
    return Protected(enclaveKey: key.dataRepresentation, encapsulated: result.encapsulated, sealed: sealed)
}

func open(_ protected: Protected, label: String) throws -> Data {
    let context = LAContext()
    // macOS shows: "kk-vps" is trying to REASON.
    context.localizedReason = "use the saved API token of \(label)"
    let key = try SecureEnclave.MLKEM1024.PrivateKey(
        dataRepresentation: protected.enclaveKey, authenticationContext: context)
    // The Touch ID window opens here.
    let shared = try key.decapsulate(protected.encapsulated)
    return try AES.GCM.open(
        AES.GCM.SealedBox(combined: protected.sealed), using: shared, authenticating: Data(label.utf8))
}

func run(_ arguments: [String]) throws -> Data {
    guard arguments.count == 3, ["seal", "open"].contains(arguments[1]) else {
        throw Failure(description: "usage: seal|open LABEL")
    }
    guard SecureEnclave.isAvailable else {
        throw Failure(description: "this Mac has no Secure Enclave")
    }
    let label = arguments[2]
    let input = try FileHandle.standardInput.readToEnd() ?? Data()
    if arguments[1] == "open" {
        return try open(JSONDecoder().decode(Protected.self, from: input), label: label)
    }
    let protected = try seal(input, label: label)
    // Prove that the fingerprint gives the secret back before the caller saves the result.
    guard try open(protected, label: label) == input else {
        throw Failure(description: "the protected secret does not give the secret back")
    }
    return try JSONEncoder().encode(protected)
}

do {
    try FileHandle.standardOutput.write(contentsOf: run(CommandLine.arguments))
} catch {
    FileHandle.standardError.write(Data("Touch ID: \(error)\n".utf8))
    exit(1)
}
