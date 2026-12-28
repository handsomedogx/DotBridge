// Local integration fixture. Both peers must use relay-only ICE policy.
package main

import (
	"bufio"
	"fmt"
	"io"
	"net"
	"os"

	"github.com/pion/logging"
	"github.com/pion/turn/v5"
)

const host = "127.0.0.1"
const realm = "dotbridge-test.localhost"

func main() {
	input := bufio.NewScanner(os.Stdin)
	if !input.Scan() {
		return
	}
	username := input.Text()
	if !input.Scan() || len(input.Text()) < 24 || username == "" {
		return
	}
	key := turn.GenerateAuthKey(username, realm, input.Text())

	socket, err := net.ListenPacket("udp4", host+":0")
	if err != nil {
		panic(err)
	}
	defer socket.Close()
	server, err := turn.NewServer(turn.ServerConfig{
		Realm:         realm,
		LoggerFactory: &logging.DefaultLoggerFactory{Writer: io.Discard},
		AuthHandler: func(r *turn.RequestAttributes) (string, []byte, bool) {
			if r.Username != username || r.Realm != realm || !r.SrcAddr.(*net.UDPAddr).IP.IsLoopback() {
				return "", nil, false
			}
			return username, key, true
		},
		PacketConnConfigs: []turn.PacketConnConfig{{
			PacketConn: socket,
			RelayAddressGenerator: &turn.RelayAddressGeneratorStatic{
				RelayAddress: net.ParseIP(host),
				Address:      host,
			},
			PermissionHandler: func(_ net.Addr, peerIP net.IP) bool {
				return peerIP.Equal(net.ParseIP(host))
			},
		}},
	})
	if err != nil {
		panic(err)
	}
	defer server.Close()
	fmt.Println(socket.LocalAddr().(*net.UDPAddr).Port)
	input.Scan() // EOF when the Python parent closes the pipe or exits.
}
