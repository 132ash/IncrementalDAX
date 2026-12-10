package main

import (
	"context"
	"flag"
	"fmt"
	p "github.com/e2b-dev/infra/packages/shared/pkg/grpc/orchestrator"
	"github.com/google/uuid"
	"google.golang.org/grpc"
	"google.golang.org/grpc/credentials/insecure"
	"google.golang.org/protobuf/types/known/emptypb"
	"google.golang.org/protobuf/types/known/timestamppb"
	"os"
	"time"
)

func main() {
	addr := flag.String("addr", "127.0.0.1:5008", "private gRPC address")
	mem := flag.Int64("memory", 2048, "guest MiB")
	cpu := flag.Int64("vcpu", 2, "vCPUs")
	timeout := flag.Duration("timeout", 120*time.Second, "RPC deadline")
	flag.Parse()
	a := flag.Args()
	if len(a) == 0 || ((a[0] == "create" || a[0] == "fork" || a[0] == "snapshot") && len(a) != 3) || (a[0] == "delete" && len(a) != 2) {
		fmt.Fprintln(os.Stderr, "usage: e2b-rpc [flags] create|fork|snapshot ID BUILD / delete ID / list")
		os.Exit(2)
	}
	c, e := grpc.NewClient(*addr, grpc.WithTransportCredentials(insecure.NewCredentials()))
	if e != nil {
		panic(e)
	}
	defer c.Close()
	cli := p.NewSandboxServiceClient(c)
	ctx, cancel := context.WithTimeout(context.Background(), *timeout)
	defer cancel()
	start := time.Now()
	var r any
	switch a[0] {
	case "create", "fork":
		r, e = cli.Create(ctx, &p.SandboxCreateRequest{StartTime: timestamppb.Now(), EndTime: timestamppb.New(time.Now().Add(4 * time.Hour)), Sandbox: &p.SandboxConfig{TemplateId: "local-template", BaseTemplateId: "local-template", BuildId: a[2], SandboxId: a[1], ExecutionId: uuid.NewString(), TeamId: "1873b749-5801-46d2-a092-4a5151c2c9a3", MaxSandboxLength: 4, EnvdVersion: "0.14.0", RamMb: *mem, Vcpu: *cpu, Snapshot: a[0] == "fork", KernelVersion: "vmlinux-6.1.158", FirecrackerVersion: "v1.17-0.5.0"}})
	case "snapshot":
		r, e = cli.Checkpoint(ctx, &p.SandboxCheckpointRequest{SandboxId: a[1], BuildId: a[2]})
	case "list":
		r, e = cli.List(ctx, &emptypb.Empty{})
	case "delete":
		r, e = cli.Delete(ctx, &p.SandboxDeleteRequest{SandboxId: a[1]})
	default:
		panic("unknown operation")
	}
	fmt.Printf("operation=%s elapsed_ms=%.3f response=%v error=%v\n", a[0], float64(time.Since(start).Microseconds())/1000, r, e)
	if e != nil {
		os.Exit(1)
	}
}
