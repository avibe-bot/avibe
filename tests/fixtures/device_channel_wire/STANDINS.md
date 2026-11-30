# Stand-in wire fixtures

These files are hand-made from the instance code (the 32-hex `link_epoch`, the
real field names and types), not generated. They stand in until the instance
side's generated canonical fixtures replace them under the same names;
`ios/AvibeTests/DeviceChannelWireContractTests.swift` parses every file here
through the App's real parsers and fails on a file it has no expectation for.
Delete this note when the generated files land.
