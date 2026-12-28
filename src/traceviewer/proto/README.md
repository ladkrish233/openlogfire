OpAMP protocol, vendored from https://github.com/open-telemetry/opamp-spec (proto/opamp/v1, Apache-2.0).
`opamp.desc` is the compiled descriptor set (`protoc --include_imports --descriptor_set_out=opamp.desc -I . opamp/v1/opamp.proto`);
`traceviewer/opamp.py` builds the message classes from it at runtime, so it works with any protobuf version.
